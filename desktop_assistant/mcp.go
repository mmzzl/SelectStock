package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// MCPServerConfig describes one external MCP server the assistant may call.
// Servers speak newline-delimited JSON-RPC 2.0 over stdio (the standard MCP
// stdio transport). Tools are only callable when explicitly exposed here;
// trading mutations are never reachable through MCP.
type MCPServerConfig struct {
	Command        string   `json:"command"`
	Args           []string `json:"args,omitempty"`
	Env            []string `json:"env,omitempty"`
	AllowTools     []string `json:"allow_tools,omitempty"` // empty = every tool except deny_tools
	DenyTools      []string `json:"deny_tools,omitempty"`
	TimeoutSec     int      `json:"timeout_sec,omitempty"`
	MaxResultRunes int      `json:"max_result_runes,omitempty"` // cap tool output fed to the LLM (default 1500)
}

const mcpMaxResultRunes = 1500

// defaultMCPDisabled is true when the user turns external tools off entirely.
func defaultMCPDisabled() bool {
	v := strings.TrimSpace(os.Getenv("SELECTSTOCK_MCP"))
	return v == "0" || strings.EqualFold(v, "off") || strings.EqualFold(v, "false")
}

// defaultBrowserMCPPath looks for the browser-mcp binary in the places it is
// normally installed on the host (env override first, then known paths).
func defaultBrowserMCPPath() string {
	if v := strings.TrimSpace(os.Getenv("SELECTSTOCK_MCP_BROWSER")); v != "" {
		if isExecutable(v) {
			return v
		}
	}
	cands := []string{
		"/data/work/browser-mcp/browser-mcp",
	}
	exeDir := ""
	if exe, err := os.Executable(); err == nil {
		exeDir = filepath.Dir(exe)
		cands = append(cands,
			filepath.Join(exeDir, "browser-mcp", "browser-mcp"),
			filepath.Join(exeDir, "browser-mcp", "browser-mcp.exe"),
		)
	}
	if home, err := os.UserHomeDir(); err == nil {
		cands = append(cands,
			filepath.Join(home, "下载", "browser-mcp", "browser-mcp"),
			filepath.Join(home, "Downloads", "browser-mcp", "browser-mcp"),
			filepath.Join(home, "下载", "browser-mcp", "browser-mcp.exe"),
			filepath.Join(home, "Downloads", "browser-mcp", "browser-mcp.exe"),
		)
	}
	for _, p := range cands {
		if isExecutable(p) {
			return p
		}
	}
	return ""
}

func isExecutable(p string) bool {
	st, err := os.Stat(p)
	return err == nil && !st.IsDir()
}

// defaultMCPServers is used when config.json has no mcp_servers key at all.
// An explicit empty object ("mcp_servers": {}) disables all external tools.
func defaultMCPServers() map[string]MCPServerConfig {
	if defaultMCPDisabled() {
		return nil
	}
	if bin := defaultBrowserMCPPath(); bin != "" {
		return map[string]MCPServerConfig{
			"browser": {
				Command: bin,
				// Uploading arbitrary local files needs the user's explicit opt-in.
				DenyTools:  []string{"browser_upload"},
				TimeoutSec: 60,
			},
		}
	}
	return nil
}

// ---------------------------------------------------------------------------
// stdio MCP client
// ---------------------------------------------------------------------------

type mcpClient struct {
	name   string
	cfg    MCPServerConfig
	cmd    *exec.Cmd
	in     io.WriteCloser
	out    *bufio.Reader
	mu     sync.Mutex
	nextID int64
	stderr *limitedBuffer
	closed bool
}

type limitedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
	max int
}

func (l *limitedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.buf.Len() < l.max {
		l.buf.Write(p)
	}
	return len(p), nil
}

func (l *limitedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return strings.TrimSpace(l.buf.String())
}

type mcpToolInfo struct {
	Name        string          `json:"name"`
	Description string          `json:"description"`
	InputSchema json.RawMessage `json:"inputSchema"`
}

type mcpRPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

func (c *mcpClient) start() error {
	cmd := exec.Command(c.cfg.Command, c.cfg.Args...)
	cmd.Env = append(os.Environ(), c.cfg.Env...)
	cmd.SysProcAttr = mcpSysProcAttr()
	in, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	outPipe, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	c.stderr = &limitedBuffer{max: 4096}
	cmd.Stderr = c.stderr
	if err := cmd.Start(); err != nil {
		return err
	}
	c.cmd = cmd
	c.in = in
	c.out = bufio.NewReaderSize(outPipe, 64*1024)
	c.closed = false
	params := map[string]any{
		"protocolVersion": "2025-06-18",
		"capabilities":    map[string]any{},
		"clientInfo":      map[string]any{"name": "selectstock-assistant", "version": "1.0"},
	}
	if _, err := c.call("initialize", params); err != nil {
		c.close()
		return fmt.Errorf("初始化 %s 失败: %w", c.name, err)
	}
	c.notify("notifications/initialized", map[string]any{})
	return nil
}

func (c *mcpClient) notify(method string, params any) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed || c.in == nil {
		return
	}
	b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "method": method, "params": params})
	_, _ = c.in.Write(append(b, '\n'))
}

func (c *mcpClient) call(method string, params any) (json.RawMessage, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed || c.in == nil {
		return nil, errors.New("MCP 进程未运行")
	}
	c.nextID++
	id := c.nextID
	req, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params})
	if _, err := c.in.Write(append(req, '\n')); err != nil {
		c.killLocked()
		return nil, fmt.Errorf("写入 MCP 失败: %w", err)
	}

	type outcome struct {
		result json.RawMessage
		err    error
	}
	ch := make(chan outcome, 1)
	go func() {
		for {
			line, err := c.out.ReadBytes('\n')
			if err != nil {
				ch <- outcome{err: fmt.Errorf("MCP 连接中断: %v", err)}
				return
			}
			line = bytes.TrimSpace(line)
			if len(line) == 0 || line[0] != '{' {
				continue
			}
			var msg struct {
				ID     *int64          `json:"id"`
				Result json.RawMessage `json:"result"`
				Error  *mcpRPCError    `json:"error"`
			}
			if json.Unmarshal(line, &msg) != nil {
				continue
			}
			if msg.ID == nil || *msg.ID != id {
				continue // server notification or unrelated response
			}
			if msg.Error != nil {
				ch <- outcome{err: fmt.Errorf("MCP 错误 %d: %s", msg.Error.Code, msg.Error.Message)}
				return
			}
			ch <- outcome{result: msg.Result}
			return
		}
	}()

	timeout := time.Duration(c.cfg.TimeoutSec) * time.Second
	if timeout <= 0 {
		timeout = 60 * time.Second
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case o := <-ch:
		if o.err != nil {
			if c.stderr != nil && c.stderr.String() != "" {
				return nil, fmt.Errorf("%v（%s）", o.err, lastLine(c.stderr.String()))
			}
			return nil, o.err
		}
		return o.result, nil
	case <-timer.C:
		c.killLocked()
		return nil, fmt.Errorf("MCP 调用 %s 超时（%s）", method, timeout)
	}
}

func lastLine(s string) string {
	lines := strings.Split(strings.TrimSpace(s), "\n")
	l := lines[len(lines)-1]
	if len(l) > 160 {
		l = l[:160]
	}
	return l
}

func (c *mcpClient) killLocked() {
	if c.cmd != nil && c.cmd.Process != nil {
		mcpKillProcess(c.cmd)
	}
	c.closed = true
}

func (c *mcpClient) close() {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return
	}
	c.killLocked()
	if c.in != nil {
		_ = c.in.Close()
	}
	if c.cmd != nil {
		_ = c.cmd.Wait()
	}
}

// ---------------------------------------------------------------------------
// manager
// ---------------------------------------------------------------------------

type exposedMCPTool struct {
	Server      string
	Tool        string
	Description string
	Schema      string
}

type mcpManager struct {
	mu      sync.Mutex
	cfgs    map[string]MCPServerConfig
	clients map[string]*mcpClient

	toolMu   sync.RWMutex
	exposed  map[string]exposedMCPTool
	byServer map[string][]mcpToolInfo
	loadErr  map[string]string
}

func newMCPManager(cfgs map[string]MCPServerConfig) *mcpManager {
	m := &mcpManager{
		cfgs:     map[string]MCPServerConfig{},
		clients:  map[string]*mcpClient{},
		exposed:  map[string]exposedMCPTool{},
		byServer: map[string][]mcpToolInfo{},
		loadErr:  map[string]string{},
	}
	for name, c := range cfgs {
		if strings.TrimSpace(c.Command) == "" {
			continue
		}
		m.cfgs[name] = c
	}
	return m
}

func (m *mcpManager) hasServers() bool {
	return m != nil && len(m.cfgs) > 0
}

func (m *mcpManager) hasServer(name string) bool {
	if m == nil {
		return false
	}
	_, ok := m.cfgs[name]
	return ok
}

func (m *mcpManager) clientLocked(server string) (*mcpClient, error) {
	if c, ok := m.clients[server]; ok && !c.isClosed() {
		return c, nil
	}
	cfg := m.cfgs[server]
	c := &mcpClient{name: server, cfg: cfg}
	if err := c.start(); err != nil {
		return nil, err
	}
	m.clients[server] = c
	return c, nil
}

func (c *mcpClient) isClosed() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.closed || c.cmd == nil
}

func exposedName(server, tool string) string {
	short := strings.TrimPrefix(tool, server+"_")
	return "mcp_" + server + "_" + short
}

func (c MCPServerConfig) toolAllowed(tool string) bool {
	for _, d := range c.DenyTools {
		if d == tool || d == "*" {
			return false
		}
	}
	if len(c.AllowTools) == 0 {
		return true
	}
	for _, a := range c.AllowTools {
		if a == tool || a == "*" {
			return true
		}
	}
	return false
}

// refresh starts each configured server (lazily) and caches its tool list.
// Errors are recorded per server and never panic; the assistant simply works
// without that server's tools until it becomes available.
func (m *mcpManager) refresh() {
	if m == nil {
		return
	}
	for server, cfg := range m.cfgs {
		m.mu.Lock()
		c, err := m.clientLocked(server)
		m.mu.Unlock()
		if err != nil {
			m.toolMu.Lock()
			m.loadErr[server] = err.Error()
			m.toolMu.Unlock()
			continue
		}
		raw, err := c.call("tools/list", map[string]any{})
		if err != nil {
			m.toolMu.Lock()
			m.loadErr[server] = err.Error()
			m.toolMu.Unlock()
			continue
		}
		var list struct {
			Tools []mcpToolInfo `json:"tools"`
		}
		if err := json.Unmarshal(raw, &list); err != nil {
			m.toolMu.Lock()
			m.loadErr[server] = "工具列表解析失败: " + err.Error()
			m.toolMu.Unlock()
			continue
		}
		m.toolMu.Lock()
		delete(m.loadErr, server)
		m.byServer[server] = list.Tools
		for _, t := range list.Tools {
			if !cfg.toolAllowed(t.Name) {
				continue
			}
			m.exposed[exposedName(server, t.Name)] = exposedMCPTool{
				Server:      server,
				Tool:        t.Name,
				Description: oneLine(t.Description),
			}
		}
		m.toolMu.Unlock()
	}
}

func oneLine(s string) string {
	s = strings.Join(strings.Fields(s), " ")
	r := []rune(s)
	if len(r) > 110 {
		s = string(r[:110]) + "…"
	}
	return s
}

// PromptSection describes available MCP tools for the LLM system prompt.
func (m *mcpManager) PromptSection() string {
	if m == nil || !m.hasServers() {
		return ""
	}
	m.toolMu.RLock()
	names := make([]string, 0, len(m.exposed))
	for n := range m.exposed {
		names = append(names, n)
	}
	// stable order
	for i := 0; i < len(names); i++ {
		for j := i + 1; j < len(names); j++ {
			if names[j] < names[i] {
				names[i], names[j] = names[j], names[i]
			}
		}
	}
	var b strings.Builder
	if len(names) > 0 {
		b.WriteString("\n\n【外部 MCP 工具（本机受控白名单，仅在用户明确需要时调用）】")
		hasBrowser, hasEM := false, false
		for _, n := range names {
			t := m.exposed[n]
			fmt.Fprintf(&b, "\n- %s：%s", n, t.Description)
			if strings.HasPrefix(n, "mcp_browser_") {
				hasBrowser = true
			}
			if strings.HasPrefix(n, "mcp_em_") {
				hasEM = true
			}
		}
		if hasBrowser {
			b.WriteString(`

浏览器类工具说明：browser_navigate 打开网址；browser_screenshot 截图（可传 save_path 保存文件）；browser_click 按 CSS 选择器点击；会话会自动建立，直接调用即可。`)
		}
		if hasEM {
			b.WriteString(`

东方财富桌面客户端工具（mcp_em_*）说明：通过 SSH 操作 Windows 虚拟机里的东方财富证券交易客户端，只能查看（状态、窗口、截图、图片 OCR、读取持仓、启动客户端），不能下单或撤单。
- 用户问东方财富客户端/交易软件里的持仓、盘面、界面内容 → 调 mcp_em_positions（读取持仓，返回带坐标的 OCR 文字和截图）或 mcp_em_analyze（对当前界面做 Python OCR 识别）；用户明确要"截个图"才调 mcp_em_screenshot。
- mcp_em_status 看连接与窗口状态；mcp_em_windows 列窗口；mcp_em_launch 启动客户端；若提示未连接或代理离线，先调 mcp_em_connect 再重试。
- 回复必须依据工具返回的文字和数字，取不到或看不清就如实说，不要编造持仓、价格或盈亏数字。`)
		}
		b.WriteString(`
MCP 工具同样一次只调用一个：{"tool":"mcp_xxx","args":{...},"reply":"..."}，调用后必须依据返回结果回答，取不到就说取不到，不要编造页面内容。`)
		if hasBrowser {
			b.WriteString(`
示例：用户说「用浏览器打开 example.com 看看标题」→ 你输出 {"tool":"mcp_browser_navigate","args":{"url":"https://example.com"},"reply":"我用浏览器打开看看～"}，拿到结果后再回答页面标题。
示例：用户说「帮我给这个页面截个图」→ 你输出 {"tool":"mcp_browser_screenshot","args":{},"reply":"好，我截个图～"}。`)
		}
		if hasEM {
			b.WriteString(`
示例：用户说「看看东方财富客户端里的持仓」→ 你输出 {"tool":"mcp_em_positions","args":{},"reply":"我去东方财富客户端看一下持仓～"}，拿到 OCR 结果后按持仓列表回答。
示例：用户说「东方财富界面现在显示什么」→ 你输出 {"tool":"mcp_em_analyze","args":{},"reply":"我截图识别一下～"}，再依据 OCR 文字回答。`)
		}
	}
	m.toolMu.RUnlock()
	if len(names) == 0 {
		m.toolMu.RLock()
		for server, e := range m.loadErr {
			fmt.Fprintf(&b, "\n【外部 MCP 工具】%s 暂不可用：%s", server, oneLine(e))
		}
		m.toolMu.RUnlock()
	}
	return b.String()
}

// ToolNames returns the currently exposed MCP tool names (for diagnostics/tests).
func (m *mcpManager) ToolNames() []string {
	if m == nil {
		return nil
	}
	m.toolMu.RLock()
	defer m.toolMu.RUnlock()
	out := make([]string, 0, len(m.exposed))
	for n := range m.exposed {
		out = append(out, n)
	}
	return out
}

// allowed reports whether exposedName is a whitelisted MCP tool.
func (m *mcpManager) allowed(name string) bool {
	if m == nil {
		return false
	}
	m.toolMu.RLock()
	defer m.toolMu.RUnlock()
	_, ok := m.exposed[name]
	return ok
}

func (m *mcpManager) lookup(name string) (exposedMCPTool, bool) {
	m.toolMu.RLock()
	t, ok := m.exposed[name]
	m.toolMu.RUnlock()
	return t, ok
}

// Call executes a whitelisted MCP tool and returns a text summary for the LLM.
func (m *mcpManager) Call(name string, args map[string]any) (string, error) {
	return m.callWithLimit(name, args, 0)
}

// CallFull is like Call but keeps a much longer result (12k runes). It is
// meant for internal monitors that parse structured tool output rather than
// feeding it to a small-context LLM.
func (m *mcpManager) CallFull(name string, args map[string]any) (string, error) {
	return m.callWithLimit(name, args, 12000)
}

func (m *mcpManager) callWithLimit(name string, args map[string]any, overrideLimit int) (string, error) {
	if m == nil {
		return "", errors.New("未配置 MCP 工具")
	}
	t, ok := m.lookup(name)
	if !ok {
		// The server may still have been starting when the prompt was built.
		m.refresh()
		t, ok = m.lookup(name)
		if !ok {
			return "", fmt.Errorf("工具 %s 不在 MCP 白名单中", name)
		}
	}
	if cfg, exists := m.cfgs[t.Server]; exists && !cfg.toolAllowed(t.Tool) {
		return "", fmt.Errorf("工具 %s 已被配置禁用", t.Tool)
	}
	if args == nil {
		args = map[string]any{}
	}
	res, err := m.callTool(t, args)
	if t.Server == "browser" && t.Tool != "browser_connect" && browserNeedsSession(err, res) {
		// Browser session is stateful: open a local headless session once and retry.
		if _, cerr := m.callTool(exposedMCPTool{Server: "browser", Tool: "browser_connect"},
			map[string]any{"mode": "local"}); cerr == nil {
			res, err = m.callTool(t, args)
		}
	}
	if err != nil {
		return "", err
	}
	limit := m.cfgs[t.Server].MaxResultRunes
	if overrideLimit > 0 {
		limit = overrideLimit
	}
	return m.formatResult(res, limit), nil
}

// browserNeedsSession reports whether the failure is just "no browser session
// yet" — either a transport error or an in-band MCP tool error (isError=true).
func browserNeedsSession(err error, res json.RawMessage) bool {
	s := ""
	if err != nil {
		s = err.Error()
	} else {
		s = rawResultText(res)
	}
	s = strings.ToLower(s)
	return strings.Contains(s, "session") || strings.Contains(s, "会话") || strings.Contains(s, "不存在")
}

func rawResultText(raw json.RawMessage) string {
	var r mcpCallResult
	if json.Unmarshal(raw, &r) != nil {
		return string(raw)
	}
	var parts []string
	for _, c := range r.Content {
		if c.Type == "text" {
			parts = append(parts, c.Text)
		}
	}
	return strings.Join(parts, " ")
}

// callTool performs one tools/call round trip and returns its raw result JSON.
func (m *mcpManager) callTool(t exposedMCPTool, args map[string]any) (json.RawMessage, error) {
	m.mu.Lock()
	c, err := m.clientLocked(t.Server)
	m.mu.Unlock()
	if err != nil {
		return nil, err
	}
	return c.call("tools/call", map[string]any{"name": t.Tool, "arguments": args})
}

type mcpContent struct {
	Type     string `json:"type"`
	Text     string `json:"text,omitempty"`
	Data     string `json:"data,omitempty"`
	MimeType string `json:"mimeType,omitempty"`
}

type mcpCallResult struct {
	Content           []mcpContent    `json:"content"`
	StructuredContent json.RawMessage `json:"structuredContent,omitempty"`
	IsError           bool            `json:"isError,omitempty"`
}

// formatResult turns an MCP tools/call result into a compact text block.
// Inline base64 images are persisted under <config>/shots and replaced by
// their path so they never flood the LLM context.
func (m *mcpManager) formatResult(raw json.RawMessage, limit int) string {
	if limit <= 0 {
		limit = mcpMaxResultRunes
	}
	var r mcpCallResult
	if err := json.Unmarshal(raw, &r); err != nil {
		return truncateRunes(string(raw), limit)
	}
	var parts []string
	for _, c := range r.Content {
		switch c.Type {
		case "text":
			if strings.TrimSpace(c.Text) != "" {
				parts = append(parts, strings.TrimSpace(c.Text))
			}
		case "image":
			if p, err := saveShot(c.Data, c.MimeType); err == nil {
				parts = append(parts, "图片已保存到 "+p)
			} else {
				parts = append(parts, "返回了一张图片（保存失败）")
			}
		}
	}
	if len(parts) == 0 && len(r.StructuredContent) > 0 {
		parts = append(parts, string(r.StructuredContent))
	}
	out := strings.Join(parts, "\n")
	if r.IsError {
		out = "工具返回错误：" + out
	}
	if strings.TrimSpace(out) == "" {
		out = "工具已执行，无返回内容"
	}
	return truncateRunes(out, limit)
}

func shotsDir() string {
	dir := filepath.Join(filepath.Dir(configPath()), "shots")
	_ = os.MkdirAll(dir, 0700)
	return dir
}

func saveShot(b64, mime string) (string, error) {
	data, err := base64.StdEncoding.DecodeString(b64)
	if err != nil {
		return "", err
	}
	ext := ".png"
	if strings.Contains(mime, "jpeg") || strings.Contains(mime, "jpg") {
		ext = ".jpg"
	}
	p := filepath.Join(shotsDir(), "shot-"+time.Now().Format("20060102-150405.000")+ext)
	if err := os.WriteFile(p, data, 0600); err != nil {
		return "", err
	}
	return p, nil
}

func truncateRunes(s string, max int) string {
	r := []rune(s)
	if len(r) <= max {
		return s
	}
	return string(r[:max]) + "…（已截断）"
}

// Close terminates every MCP server process and its children.
func (m *mcpManager) Close() {
	if m == nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, c := range m.clients {
		c.close()
	}
}
