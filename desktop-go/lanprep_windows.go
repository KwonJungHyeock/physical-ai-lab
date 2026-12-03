//go:build windows

package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

// prepareLAN gives the PC's cabled port the robot-side address with one elevated PowerShell (the
// "allow" window). 2026-12-03: the address now stays for as long as this program runs, so 21 robots set up
// one after another ask for the "allow" window once, and no timer takes the address away in the middle of
// an install. The elevated PowerShell watches this program and puts the port back to automatic (DHCP)
// when it ends, however it ends (window closed, crash). Only a port with no address from a network is
// changed (lanCandidate), and such a port was on automatic, so going back to automatic restores it.
// An address left behind (the PC was switched off while this program ran) is taken over the same way:
// by the next install, or when the 로봇 설치 도구 starts (adoptLeftoverLAN).
var (
	lanMu   sync.Mutex
	lanHeld bool // an elevated watcher of this run holds the address and gives it back when we end
)

func prepareLANWindows() (func(), error) {
	lanMu.Lock()
	defer lanMu.Unlock()
	keep := func() {} // nothing to give back per robot: the watcher does it when this program ends
	if lanHeld {
		// The cable was moved to the next robot: the address shows again a moment after the link comes up.
		for i := 0; i < 20; i++ {
			if hasPCLAN() {
				return keep, nil
			}
			time.Sleep(500 * time.Millisecond)
		}
	} else if hasPCLAN() && leftoverLANPort() == 0 {
		return keep, nil // an address on the robot's side set by hand: left alone
	}
	ports := thisPCPorts()
	idx := leftoverLANPort()
	if idx == 0 {
		idx, _ = lanCandidate(ports)
	}
	if idx == 0 {
		return nil, fmt.Errorf("%w %s", errNoLANPort, lanReport(ports))
	}
	if err := holdLAN(idx); err != nil {
		return nil, err
	}
	for i := 0; i < 40; i++ {
		if hasPCLAN() {
			time.Sleep(2 * time.Second) // Windows checks the address is free before using it
			return keep, nil
		}
		time.Sleep(500 * time.Millisecond)
	}
	return nil, errors.New("PC 랜 포트의 주소를 바꾸지 못했어요. 랜선을 다시 꽂고 한 번 더 해 보세요.")
}

// leftoverLANPort: the port that has exactly our install address (192.168.127.2), 0 when none.
func leftoverLANPort() int {
	for _, p := range thisPCPorts() {
		for _, ip := range p.IPv4 {
			if ip.String() == pcLAN {
				return p.Index
			}
		}
	}
	return 0
}

// holdLAN starts the elevated watcher: the address on port idx now, automatic (DHCP) again when this
// program is gone. Call with lanMu held.
func holdLAN(idx int) error {
	script := filepath.Join(os.TempDir(), fmt.Sprintf("eduino-lan-%d.ps1", os.Getpid()))
	body := fmt.Sprintf("$ErrorActionPreference = 'SilentlyContinue'\r\n"+
		"$tool = Get-Process -Id %[3]d\r\n"+
		"netsh interface ipv4 set address name=%[1]d source=static address=%[2]s mask=255.255.255.0 gateway=none\r\n"+
		// Until the tool ends. Not known at all (it ended before we looked): the address goes back at once.
		"while ($tool -and -not $tool.HasExited) { Start-Sleep -Seconds 2 }\r\n"+
		"netsh interface ipv4 set address name=%[1]d source=dhcp\r\n"+
		"Remove-Item -LiteralPath $PSCommandPath\r\n", idx, pcLAN, os.Getpid())
	// With a BOM: Windows PowerShell reads a file without one in the ANSI code page (a Korean user name in the path).
	if err := os.WriteFile(script, append([]byte("\xef\xbb\xbf"), body...), 0o644); err != nil {
		return err
	}
	q := func(s string) string { return "'" + strings.ReplaceAll(s, "'", "''") + "'" }
	// Start-Process joins ArgumentList with spaces: the path goes in double quotes.
	cmd := exec.Command("powershell", "-NoProfile", "-NonInteractive", "-Command",
		"Start-Process -FilePath powershell -Verb RunAs -WindowStyle Hidden -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',"+q(`"`+script+`"`)+")")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	if err := cmd.Run(); err != nil {
		_ = os.Remove(script)
		return errLANDenied
	}
	lanHeld = true
	return nil
}

// adoptLeftoverLAN: at the start of the 로봇 설치 도구, an install address left on a port by an earlier run
// (the PC was switched off before it was given back) gets a watcher, which gives it back when this program ends.
func adoptLeftoverLAN() {
	lanMu.Lock()
	defer lanMu.Unlock()
	idx := leftoverLANPort()
	if idx == 0 || lanHeld {
		return
	}
	fmt.Println("  지난번 설치 때 PC 랜 포트에 남은 주소(" + pcLAN + ")가 있어요.")
	fmt.Println("  '이 앱이 디바이스를 변경하도록 허용' 창에서 [예] 를 누르면, 이 프로그램을 끌 때 자동으로 되돌려요.")
	if err := holdLAN(idx); err != nil {
		fmt.Println("  되돌리지 못했어요. 다음 설치 때 다시 물어봐요.")
	}
}

func init() { prepareLAN = prepareLANWindows }
