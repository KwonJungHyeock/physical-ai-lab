// fakerobot: a pretend new robot on this PC, for trying 새 로봇 설치 without a robot (and for screenshots).
// It answers SSH like a factory myCobot 280 RDK X5 (sunrise/sunrise), takes the kit the tool uploads,
// and plays install.py's log (the same lines, a few seconds per step), ending with a result file.
// Nothing is installed anywhere: the kit lands in a temp folder that is removed at the end.
//
//	go run ./fakerobot -port 2222              then: PAI_SETUP_PORT=2222 "로봇 설치 도구.exe", host 127.0.0.1
//	-mode ok | wifi-fail | badpass | stall     -step 2s (time per install step)
package main

import (
	"archive/tar"
	"encoding/binary"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"crypto/ed25519"
	"crypto/rand"
	"golang.org/x/crypto/ssh"
)

var (
	port = flag.String("port", "2222", "SSH port on 127.0.0.1")
	mode = flag.String("mode", "ok", "ok | wifi-fail | badpass | stall")
	step = flag.Duration("step", 2*time.Second, "time per install step")

	mu      sync.Mutex
	logText []string
	result  string
	dir     string
)

func say(format string, a ...any) {
	mu.Lock()
	logText = append(logText, strings.Split(fmt.Sprintf(format, a...), "\n")...)
	mu.Unlock()
}

func wifiValue(key string) string {
	b, _ := os.ReadFile(filepath.Join(dir, "eduino", "wifi.txt"))
	for _, l := range strings.Split(strings.TrimPrefix(string(b), "\ufeff"), "\n") {
		l = strings.TrimSpace(l)
		if k, v, ok := strings.Cut(l, "="); ok && strings.TrimSpace(k) == key {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

// install plays robot-python/usb-kit/install.py (the order of c3f4495: Wi-Fi is step 2).
func install() {
	ssid, label := wifiValue("와이파이"), wifiValue("사용자")
	wait := func() { time.Sleep(*step) }
	say("\n[1/4] 콘솔 파일 풀기")
	wait()
	say("  풀었어요: /home/sunrise/robot_console")
	say("\n[2/4] 로봇 핫스팟 끄기 · 교실 Wi-Fi 연결 (먼저)")
	wait()
	say("  핫스팟을 껐어요 (다음에 켜도 다시 켜지지 않아요)")
	ok := *mode != "wifi-fail"
	if *mode == "stall" {
		select {}
	}
	stamp := time.Now().Format("2006-01-02 15:04")
	if ok {
		say("  Wi-Fi 연결: %s 에 붙었어요 (192.168.0.52)", ssid)
		result = fmt.Sprintf("%s\n로봇: ubuntu-52   사용자: %s\n결과: 성공 — %s 에 붙었어요\n로봇 ID: 52   주소: 무선 192.168.0.52\nPC 브라우저: http://192.168.0.52:8080/console\n버전: 가상 로봇 (설치 흉내)\n", stamp, label, ssid)
	} else {
		say("  Wi-Fi 연결 실패: '%s' 를 찾지 못했어요 (이름 · 2.4GHz 확인)", ssid)
		result = fmt.Sprintf("%s\n로봇: ubuntu-52   사용자: %s\n결과: 실패 — '%s' 를 찾지 못했어요\n", stamp, label, ssid)
	}
	say("\n[3/4] 전원을 켜면 콘솔 서버가 저절로 켜지게")
	wait()
	say("  로봇: 로봇팔 myCobot (server.py)")
	say("\n[4/4] USB 로 Wi-Fi 바꾸기·업데이트 (앞으로는 USB 를 꽂기만)")
	wait()
	say("  설치했어요: eduino-usb (USB 를 꽂으면 새 키트로 업데이트하고 eduino/wifi.txt 를 읽어 연결)")
	if ok {
		say("\n끝났어요.")
		say("  PC 에서 열기 (로봇 ID 52)\n    주소: http://192.168.0.52:8080/console")
		say("<<EXIT 0>>")
	} else {
		say("\n설치는 끝났지만 Wi-Fi 연결은 실패했어요 (위 메시지와 USB 의 결과 파일 참고).")
		say("<<EXIT 1>>")
	}
}

func untar(r io.Reader) error {
	tr := tar.NewReader(r)
	var n int64
	for {
		h, err := tr.Next()
		if err == io.EOF {
			log.Printf("키트를 받았어요: %.1f MB", float64(n)/(1<<20))
			return nil
		}
		if err != nil {
			return err
		}
		p := filepath.Join(dir, filepath.FromSlash(h.Name))
		if !strings.HasPrefix(p, dir) {
			return fmt.Errorf("bad name %q", h.Name)
		}
		os.MkdirAll(filepath.Dir(p), 0o755)
		f, err := os.Create(p)
		if err != nil {
			return err
		}
		c, err := io.Copy(f, tr)
		f.Close()
		n += c
		if err != nil {
			return err
		}
	}
}

func run(line string, ch ssh.Channel) int {
	switch {
	case strings.Contains(line, "/proc/device-tree/model"):
		fmt.Fprint(ch, "D-Robotics RDK X5 V1.0\n1000\n")
	case strings.Contains(line, "tar -x"):
		os.RemoveAll(filepath.Join(dir, "eduino"))
		if err := untar(ch); err != nil {
			fmt.Fprintln(ch.Stderr(), err)
			return 1
		}
	case strings.Contains(line, "run.sh"):
		pass := ""
		if strings.HasPrefix(line, "sudo") {
			b := make([]byte, 256)
			n, _ := ch.Read(b)
			pass = strings.TrimSpace(string(b[:n]))
			if pass != "sunrise" || *mode == "badpass" {
				fmt.Fprintln(ch, "Sorry, try again.")
				return 1
			}
		}
		mu.Lock()
		logText, result = nil, ""
		mu.Unlock()
		go install()
		log.Print("설치를 시작했어요 (흉내)")
		fmt.Fprintln(ch, "started")
	case strings.Contains(line, "install.log"):
		mu.Lock()
		l := logText
		if len(l) > 40 {
			l = l[len(l)-40:]
		}
		fmt.Fprint(ch, strings.Join(l, "\n"), "\n<<RESULT>>\n", result)
		mu.Unlock()
	default:
		log.Printf("모르는 명령: %s", line)
		return 127
	}
	return 0
}

func main() {
	flag.Parse()
	var err error
	if dir, err = os.MkdirTemp("", "fakerobot"); err != nil {
		log.Fatal(err)
	}
	defer os.RemoveAll(dir)
	_, key, _ := ed25519.GenerateKey(rand.Reader)
	signer, _ := ssh.NewSignerFromKey(key)
	cfg := &ssh.ServerConfig{PasswordCallback: func(c ssh.ConnMetadata, p []byte) (*ssh.Permissions, error) {
		if c.User() == "sunrise" && string(p) == "sunrise" {
			return nil, nil
		}
		return nil, fmt.Errorf("wrong password")
	}}
	cfg.AddHostKey(signer)
	ln, err := net.Listen("tcp", "127.0.0.1:"+*port)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("가상 공장 로봇: 127.0.0.1:%s (sunrise) · mode=%s", *port, *mode)
	for {
		c, err := ln.Accept()
		if err != nil {
			return
		}
		go func() {
			_, chans, reqs, err := ssh.NewServerConn(c, cfg)
			if err != nil {
				return
			}
			go ssh.DiscardRequests(reqs)
			for nc := range chans {
				ch, in, err := nc.Accept()
				if err != nil {
					continue
				}
				go func() {
					defer ch.Close()
					for req := range in {
						if req.Type != "exec" {
							req.Reply(false, nil)
							continue
						}
						n := binary.BigEndian.Uint32(req.Payload)
						req.Reply(true, nil)
						code := run(string(req.Payload[4:4+n]), ch)
						ch.SendRequest("exit-status", false, binary.BigEndian.AppendUint32(nil, uint32(code)))
						return
					}
				}()
			}
		}()
	}
}
