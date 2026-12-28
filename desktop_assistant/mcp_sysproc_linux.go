//go:build linux

package main

import (
	"os/exec"
	"syscall"
)

// mcpSysProcAttr puts the MCP server and its children (e.g. headless Chrome
// spawned by browser-mcp) in their own process group and asks the kernel to
// kill the server if the assistant dies, so no browser is left orphaned.
func mcpSysProcAttr() *syscall.SysProcAttr {
	return &syscall.SysProcAttr{Setpgid: true, Pdeathsig: syscall.SIGKILL}
}

func mcpKillProcess(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	if pgid, err := syscall.Getpgid(cmd.Process.Pid); err == nil && pgid > 0 {
		_ = syscall.Kill(-pgid, syscall.SIGKILL)
		return
	}
	_ = cmd.Process.Kill()
}
