//go:build !linux

package main

import (
	"os/exec"
	"syscall"
)

func mcpSysProcAttr() *syscall.SysProcAttr { return nil }

func mcpKillProcess(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	_ = cmd.Process.Kill()
}
