package main

import (
	"bytes"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
)

const (
	defaultTTSVoice = "female2"
	voiceRoot       = "/data/work/SelectStock/desktop_assistant/voice"
)

var (
	voiceMu sync.Mutex
	voiceOn = runtime.GOOS == "linux"
)

func setVoiceOn(on bool) { voiceOn = on }

func voiceEnabled() bool {
	if os.Getenv("SELECTSTOCK_VOICE") == "0" {
		return false
	}
	if os.Getenv("SELECTSTOCK_VOICE") == "1" {
		return true
	}
	return voiceOn
}

// speakText announces a short Chinese line using Speech Dispatcher (Linux) or
// a user-configured TTS command. Non-blocking, best-effort, never fatal.
func speakText(text string) {
	if !voiceEnabled() || strings.TrimSpace(text) == "" {
		return
	}
	text = strings.ReplaceAll(text, "\"", " ")
	text = strings.ReplaceAll(text, "`", " ")
	if cmd := os.Getenv("SELECTSTOCK_TTS_CMD"); cmd != "" {
		go runShellTTS(cmd, text)
		return
	}
	if runtime.GOOS != "linux" {
		return
	}
	go func() {
		voiceMu.Lock()
		defer voiceMu.Unlock()
		c := exec.Command("spd-say", "-l", "cmn", "-v", defaultTTSVoice, "-r", "-10", text)
		if err := c.Run(); err != nil {
			log.Printf("tts failed: %v", err)
		}
	}()
}

func runShellTTS(tmpl, text string) {
	voiceMu.Lock()
	defer voiceMu.Unlock()
	parts := strings.Fields(tmpl)
	if len(parts) == 0 {
		return
	}
	for i, p := range parts {
		parts[i] = strings.ReplaceAll(p, "{text}", text)
	}
	c := exec.Command(parts[0], parts[1:]...)
	if err := c.Run(); err != nil {
		log.Printf("tts failed: %v", err)
	}
}

// listenOnce records a short clip and transcribes it locally. Returns "" when
// unavailable or nothing recognized. Safe to call from a goroutine.
func listenOnce(seconds int) string {
	if seconds <= 0 {
		seconds = 5
	}
	if runtime.GOOS != "linux" {
		return ""
	}
	py := filepath.Join(voiceRoot, ".venv", "bin", "python")
	script := filepath.Join(voiceRoot, "stt.py")
	if _, err := os.Stat(py); err != nil {
		log.Printf("stt not installed: %s", py)
		return ""
	}
	voiceMu.Lock()
	defer voiceMu.Unlock()
	c := exec.Command(py, script, "--seconds", itoa(seconds))
	// Use the reachable domestic mirror by default for the first model download.
	env := append(os.Environ(), "HF_ENDPOINT=https://hf-mirror.com")
	c.Env = env
	var out, errb bytes.Buffer
	c.Stdout = &out
	c.Stderr = &errb
	if err := c.Run(); err != nil {
		log.Printf("stt failed: %v %s", err, strings.TrimSpace(errb.String())[:min(160, errb.Len())])
		return ""
	}
	return strings.TrimSpace(out.String())
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	var b [20]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	if neg {
		i--
		b[i] = '-'
	}
	return string(b[i:])
}
