package main

import (
	"embed"
	"log"
	"os"
	"strings"
	"time"

	"github.com/egoist/mygo"
	"github.com/egoist/mygo/ui"
)

//go:embed assets/mascot.png assets/avatar.png
var assets embed.FS

const (
	collapsedW = 216
	collapsedH = 290
	expandedW  = 376
	expandedH  = 560
	margin     = 18
)

var (
	inkDark   = ui.RGBA(38, 46, 60, 1)
	inkLight  = ui.RGBA(238, 241, 248, 1)
	inkMuted  = ui.RGBA(160, 170, 190, 1)
	cardDark  = ui.RGBA(26, 32, 46, 0.94)
	cardLight = ui.RGBA(252, 250, 252, 0.96)
	accent    = ui.Hex("#d98ca6")
	accentDim = ui.Hex("#89a4c9")
)

type assistantApp struct {
	cfg       Config
	client    *apiClient
	assistant *Assistant
	win       *mygo.Window

	snap     Snapshot
	expanded bool
	mascot   ui.ImageSource
	avatar   ui.ImageSource

	bubble         string
	bubbleUntil    time.Time
	proactive      *proactiveEngine
	pendingAction  *ProposedAction
	voiceListening bool

	input  string
	chat   []string
	status string
}

// activeAssistant lets main() release external tool processes on exit.
var activeAssistant *Assistant

func newAssistantApp() *assistantApp {
	cfg := loadConfig()
	a := &assistantApp{
		cfg:       cfg,
		assistant: newAssistant(cfg),
		status:    "连接中…",
	}
	activeAssistant = a.assistant
	a.client = newAPIClient(a.cfg)
	a.expanded = a.cfg.Expanded || os.Getenv("SELECTSTOCK_ASSISTANT_EXPANDED") == "1"
	if b, err := assets.ReadFile("assets/mascot.png"); err == nil {
		a.mascot, _ = ui.DecodeImage(b)
	}
	var avatarBytes []byte
	if b, err := assets.ReadFile("assets/avatar.png"); err == nil {
		avatarBytes = b
		a.avatar, _ = ui.DecodeImage(b)
	}
	if a.cfg.Voice != nil {
		setVoiceOn(*a.cfg.Voice)
	}
	a.proactive = newProactiveEngine(avatarBytes)
	a.chat = []string{"小助理: 你好呀～我是 SelectStock 的桌面小助理。我会主动盯着持仓、止损/保本、委托和消息，有情况第一时间提醒你；也可以随时问我任何事。"}
	// Restore recent conversation on restart so long-term memory is visible.
	for _, t := range a.assistant.mem.recentTurns(8) {
		prefix := "我: "
		if t.Role == "assistant" {
			prefix = "小助理: "
		}
		a.chat = append(a.chat, prefix+t.Text)
	}
	return a
}

func (a *assistantApp) closeToBottomRight() (int, int) {
	w, h := collapsedW, collapsedH
	if a.expanded {
		w, h = expandedW, expandedH
	}
	d := mygo.Screen.PrimaryDisplay().WorkArea
	x := d.X + d.Width - w - margin
	y := d.Y + d.Height - h - margin
	if x < d.X {
		x = d.X
	}
	if y < d.Y {
		y = d.Y
	}
	return x, y
}

func (a *assistantApp) start() {
	// Fetch once before creating the window so the very first frame already
	// shows live data instead of a flash of "offline".
	first := a.client.poll()
	a.snap = first
	if first.APIOnline {
		a.status = "在线 · " + time.Now().Format("15:04:05")
	} else {
		a.status = "离线 · 重试中"
	}
	// Establish the proactive baseline without alerting on historical events.
	a.proactive.handle(a, &first)

	w, h := collapsedW, collapsedH
	if a.expanded {
		w, h = expandedW, expandedH
	}
	x, y := a.closeToBottomRight()
	if a.cfg.X != 0 || a.cfg.Y != 0 {
		d := mygo.Screen.PrimaryDisplay().WorkArea
		if a.cfg.X >= d.X && a.cfg.X+w <= d.X+d.Width &&
			a.cfg.Y >= d.Y && a.cfg.Y+h <= d.Y+d.Height {
			x, y = a.cfg.X, a.cfg.Y
		}
	}
	a.win = mygo.NewWindow(mygo.WindowOptions{
		Title:           "SelectStock 小助理",
		X:               x,
		Y:               y,
		Width:           w,
		Height:          h,
		Frameless:       true,
		Transparent:     true,
		AlwaysOnTop:     a.cfg.TopMost,
		DisableMaximize: true,
		SkipTaskbar:     true,
		Content:         ui.View(a.view),
	})
	a.win.OnMove(func() {
		x, y := a.win.Position()
		a.cfg.X, a.cfg.Y = x, y
		saveConfig(a.cfg)
	})
	a.win.OnClose(func(*mygo.CloseEvent) {
		a.cfg.Expanded = a.expanded
		saveConfig(a.cfg)
	})

	go a.pollLoop()
	// Background monitoring of real positions in the EastMoney desktop client
	// (periodic OCR refresh + live quote alerts).
	go a.emMonitorLoop()
}

// statusBubble is the default collapsed-bubble text: real account first, paper
// book only when no real snapshot exists.
func (a *assistantApp) statusBubble() string {
	if a.assistant != nil {
		if line := a.assistant.realBubbleLine(); line != "" {
			return line
		}
	}
	return "纸面 " + a.snap.Bubble()
}

func (a *assistantApp) pollLoop() {
	ticker := time.NewTicker(30 * time.Second)
	defer ticker.Stop()
	for range ticker.C {
		a.refresh()
	}
}

func (a *assistantApp) refresh() {
	snap := a.client.poll()
	a.win.Update(func() {
		a.snap = snap
		if snap.APIOnline {
			a.status = "在线 · " + time.Now().Format("15:04:05")
		} else {
			a.status = "离线 · 重试中"
		}
		if snap.LastError != "" {
			log.Printf("poll error: %s", snap.LastError)
		}
	})
	// Proactive monitoring: detect new messages, fills, risk level changes and
	// write them to bubble + desktop notification + chat with concrete advice.
	a.proactive.handle(a, &snap)
}

func (a *assistantApp) setBubble(text string) {
	a.bubble = text
	a.bubbleUntil = time.Now().Add(25 * time.Second)
}

func (a *assistantApp) toggleExpanded() {
	a.expanded = !a.expanded
	a.cfg.Expanded = a.expanded
	x, y := a.closeToBottomRight()
	a.win.SetSize(expandedW, expandedH)
	if !a.expanded {
		a.win.SetSize(collapsedW, collapsedH)
	}
	a.win.SetPosition(x, y)
	a.cfg.X, a.cfg.Y = x, y
	saveConfig(a.cfg)
	a.win.Invalidate()
}

const thinkingLine = "小助理: 正在想…"

// send runs on the UI thread: it posts the question and a placeholder, then
// computes the LLM reply in a goroutine so the window stays responsive.
func (a *assistantApp) send() {
	q := strings.TrimSpace(a.input)
	if q == "" {
		return
	}
	a.input = ""
	a.chat = append(a.chat, "我: "+q, thinkingLine)
	if len(a.chat) > 40 {
		a.chat = a.chat[len(a.chat)-40:]
	}
	a.win.Invalidate()

	snap := a.snap // read-only copy for the worker
	go func() {
		ans, action := a.assistant.ReplyWithAction(q, &snap)
		if ans == "" {
			ans = "嗯…我这边暂时没想明白，稍后再问我一次好吗～"
		}
		a.win.Update(func() {
			for i := len(a.chat) - 1; i >= 0; i-- {
				if a.chat[i] == thinkingLine {
					a.chat = append(a.chat[:i], a.chat[i+1:]...)
					break
				}
			}
			for _, line := range strings.Split(ans, "\n") {
				a.chat = append(a.chat, "小助理: "+line)
			}
			if action != nil && action.Type == "open_console" {
				a.pendingAction = action
			}
			if len(a.chat) > 40 {
				a.chat = a.chat[len(a.chat)-40:]
			}
			// Speak short conversational answers when voice is on.
			if voiceEnabled() && len(ans) <= 120 {
				speakText(ans)
			}
		})
	}()
}

func (a *assistantApp) listenAndSend() {
	a.win.Update(func() { a.voiceListening = true })
	go func() {
		text := listenOnce(5)
		a.win.Update(func() {
			a.voiceListening = false
			if text == "" {
				a.chat = append(a.chat, "小助理: 没听清呀，再说一次或直接打字给我吧～")
				if len(a.chat) > 40 {
					a.chat = a.chat[len(a.chat)-40:]
				}
				return
			}
			a.input = text
			a.send()
		})
	}()
}

func (a *assistantApp) confirmAction() {
	if a.pendingAction == nil {
		return
	}
	switch a.pendingAction.Type {
	case "open_console":
		a.proactive.openConsole(a)
	}
	a.pendingAction = nil
	a.win.Invalidate()
}

func (a *assistantApp) menu(m *ui.Menu) {
	if m.Item("刷新数据").Chosen() {
		go a.refresh()
	}
	if m.Item("展开/收起").Chosen() {
		a.toggleExpanded()
	}
	if m.Item("回到右下角").Chosen() {
		x, y := a.closeToBottomRight()
		a.win.SetPosition(x, y)
		a.cfg.X, a.cfg.Y = x, y
		saveConfig(a.cfg)
	}
	if m.Item("窗口置顶").Checked(a.cfg.TopMost).Chosen() {
		a.cfg.TopMost = !a.cfg.TopMost
		a.win.SetAlwaysOnTop(a.cfg.TopMost)
		saveConfig(a.cfg)
	}
	if m.Item("桌面主动提醒").Checked(a.cfg.notificationsOn()).Chosen() {
		on := !a.cfg.notificationsOn()
		a.cfg.Notify = &on
		saveConfig(a.cfg)
	}
	if m.Item("每日例行安排").Checked(a.cfg.dailyOn()).Chosen() {
		on := !a.cfg.dailyOn()
		a.cfg.Daily = &on
		saveConfig(a.cfg)
	}
	if m.Item("语音播报").Checked(voiceEnabled()).Chosen() {
		on := !voiceEnabled()
		setVoiceOn(on)
		a.cfg.Voice = &on
		saveConfig(a.cfg)
	}
	if m.Item("更新东方财富持仓").Chosen() {
		go a.emRefreshManual()
	}
	if m.Item("打开控制台").Chosen() {
		a.proactive.openConsole(a)
	}
	m.Separator()
	if m.Item("退出小助理").Chosen() {
		a.win.Close()
		mygo.App.Quit()
	}
}

func (a *assistantApp) view(c *ui.Context) {
	c.Root().Background(ui.Transparent)

	if a.expanded {
		a.viewExpanded(c)
	} else {
		a.viewCollapsed(c)
	}
}

func (a *assistantApp) viewCollapsed(c *ui.Context) {
	ui.Box(c).Fill().Padding(2).Children(func() {
		col := ui.Column(c).Fill().Radius(16).
			Background(ui.RGBA(0, 0, 0, 0)).AlignItems(ui.Center)
		col.ContextMenu(a.menu)
		col.Children(func() {
			// Speech bubble with the key live status / recent alert. Real
			// account first; paper book only as fallback or labelled 纸面.
			bubbleText := a.statusBubble()
			if time.Now().Before(a.bubbleUntil) && a.bubble != "" {
				bubbleText = a.bubble
			}
			bubble := ui.Column(c).Width(200).Radius(12).Padding(8, 10).
				Background(cardLight).Shadow(0, 2, 12, 0, ui.RGBA(20, 25, 40, 0.22)).
				OnClick(a.toggleExpanded)
			bubble.Children(func() {
				ui.Text(c, bubbleText).FontSize(12).TextColor(inkDark).MaxLines(2)
			})

			// Mascot: click to expand the assistant panel.
			if a.mascot != nil {
				ui.Image(c, a.mascot).Width(198).Height(214).
					OnClick(a.toggleExpanded)
			} else {
				ui.Text(c, "小助理").FontSize(20).Bold().TextColor(accent).
					Padding(24, 0, 24, 0).OnClick(a.toggleExpanded)
			}

			// Tiny action row so the window can always be dragged or dismissed.
			bar := ui.Row(c).Width(190).Height(24).Gap(4).
				AlignItems(ui.Center).DragWindow()
			bar.Children(func() {
				ui.Box(c).Grow(1)
				ui.Button(c, "对话").FontSize(11).Padding(2, 6).
					Background(ui.Transparent).TextColor(accentDim).OnClick(a.toggleExpanded)
				ui.Button(c, "刷新").FontSize(11).Padding(2, 6).
					Background(ui.Transparent).TextColor(accentDim).OnClick(func() { go a.refresh() })
				ui.Button(c, "×").FontSize(12).Padding(2, 6).
					Background(ui.Transparent).TextColor(inkMuted).OnClick(func() {
					mygo.App.Quit()
				})
			})
		})
	})
}

func (a *assistantApp) viewExpanded(c *ui.Context) {
	ui.Box(c).Fill().Padding(4).Children(func() {
		card := ui.Column(c).Fill().Radius(16).Background(cardDark).Clip().
			Shadow(0, 6, 26, 0, ui.RGBA(10, 14, 26, 0.38))
		card.ContextMenu(a.menu)
		card.Children(func() {
			// Draggable title bar
			top := ui.Row(c).Height(48).Padding(0, 10).Gap(8).
				AlignItems(ui.Center).DragWindow()
			top.Children(func() {
				if a.avatar != nil {
					ui.Image(c, a.avatar).Width(34).Height(34).Radius(17)
				}
				ui.Column(c).Grow(1).Children(func() {
					ui.Text(c, "SelectStock 小助理").FontSize(14).Bold().TextColor(inkLight)
					ui.Text(c, a.status).FontSize(10).TextColor(inkMuted)
				})
				ui.Button(c, "—").FontSize(14).Padding(3, 7).
					Background(ui.Transparent).TextColor(inkMuted).OnClick(a.toggleExpanded)
				ui.Button(c, "×").FontSize(14).Padding(3, 7).
					Background(ui.Transparent).TextColor(inkMuted).OnClick(func() {
					mygo.App.Quit()
				})
			})

			// Live overview (read-only): real EastMoney positions first, then
			// the paper-book shadow account as a labelled one-line reference.
			ui.Column(c).Padding(4, 12, 6, 12).Children(func() {
				realShown := false
				if a.assistant != nil {
					for _, line := range a.assistant.realOverviewLines() {
						realShown = true
						ui.Text(c, line).FontSize(11).TextColor(inkLight).Padding(1, 0)
					}
				}
				if !realShown {
					for _, line := range a.snap.SummaryLines() {
						ui.Text(c, line).FontSize(11).TextColor(inkLight).Padding(1, 0)
					}
				} else if line := a.assistant.paperLine(&a.snap); line != "" {
					ui.Text(c, line).FontSize(10).TextColor(inkMuted).Padding(1, 0)
				}
			})

			ui.Box(c).Height(1).Background(ui.RGBA(255, 255, 255, 0.08))

			// Proactive alert strip: latest thing the assistant noticed on its own.
			if ev := a.proactive.latest; ev != nil {
				ui.Row(c).Padding(4, 12, 4, 12).Gap(6).AlignItems(ui.Center).Children(func() {
					ui.Column(c).Grow(1).Children(func() {
						ui.Text(c, "主动提醒 · "+ev.Title).FontSize(10).Bold().TextColor(accent)
						if ev.Advice != "" {
							ui.Text(c, "建议："+ev.Advice).FontSize(10).TextColor(inkMuted).MaxLines(2)
						}
					})
					if ev.Action == "console" {
						ui.Button(c, "去处理").FontSize(10).Padding(3, 7).
							Background(accentDim).TextColor(inkDark).
							OnClick(func() { a.proactive.openConsole(a) })
					}
				})
				ui.Box(c).Height(1).Background(ui.RGBA(255, 255, 255, 0.08))
			}

			// Chat / Q&A area
			sc := ui.Scroll(c).Grow(1).Padding(8, 12).Children(func() {
				for _, line := range a.chat {
					mine := strings.HasPrefix(line, "我: ")
					body := strings.TrimPrefix(strings.TrimPrefix(line, "我: "), "小助理: ")
					prefix := "小助理"
					col := accentDim
					if mine {
						prefix = "我"
						col = accent
					}
					ui.Column(c).Fill().Radius(9).Padding(6, 9).
						Background(ui.RGBA(255, 255, 255, 0.05)).Children(func() {
						ui.Text(c, prefix).FontSize(10).Bold().TextColor(col)
						ui.Text(c, body).FontSize(12).TextColor(inkLight)
					})
				}
			})
			_ = sc

			ui.Box(c).Height(1).Background(ui.RGBA(255, 255, 255, 0.08))

			// Pending action proposed by the LLM brain (user confirms explicitly).
			if act := a.pendingAction; act != nil {
				ui.Row(c).Padding(4, 12, 4, 12).Gap(6).AlignItems(ui.Center).Children(func() {
					ui.Text(c, "小助理想："+act.Label+"？").FontSize(10).TextColor(accent).Grow(1)
					ui.Button(c, "确认").FontSize(10).Padding(3, 8).
						Background(accent).TextColor(inkDark).OnClick(a.confirmAction)
					ui.Button(c, "不用").FontSize(10).Padding(3, 8).
						Background(ui.Transparent).TextColor(inkMuted).OnClick(func() {
						a.pendingAction = nil
						a.win.Invalidate()
					})
				})
			}

			// Input row
			ui.Row(c).Height(46).Padding(6, 10).Gap(6).AlignItems(ui.Center).Children(func() {
				field := ui.TextInputBase(c, &a.input).Placeholder("问我 / 让我做事…").
					FontSize(12).Grow(1).Padding(6, 10).Radius(8).
					Background(ui.RGBA(255, 255, 255, 0.09))
				if field.Submitted() {
					a.send()
				}
				voiceLabel := "语音"
				if a.voiceListening {
					voiceLabel = "听…"
				}
				ui.Button(c, "分析").FontSize(11).Padding(6, 8).
					Background(ui.RGBA(255, 255, 255, 0.09)).TextColor(inkLight).
					OnClick(func() {
						a.input = "帮我分析一下当前持仓"
						a.send()
					})
				ui.Button(c, voiceLabel).FontSize(11).Padding(6, 8).
					Background(ui.RGBA(255, 255, 255, 0.09)).TextColor(inkLight).
					OnClick(a.listenAndSend)
				if ui.Button(c, "发送").FontSize(12).Padding(6, 12).
					Background(accent).Clicked() {
					a.send()
				}
			})
		})
	})
}
