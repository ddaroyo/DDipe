# DDipe WebApp (NewPipe v0.29.3 Universal Web Edition)

`NewPipe_v0.29.3.apk` (`NewPipeExtractor v0.26.2`) 분석을 바탕으로 재설계한 무광고·경량 스트리밍 웹앱입니다.  
**iPad 1세대(iOS 5.1.1 Safari)**부터 최신 **iOS / iPadOS / Android / PC**까지 설치 없이 브라우저 및 홈 화면 웹앱(PWA)으로 즉시 접속해 사용할 수 있습니다.

## 접속 주소 (QNAP NAS 단독 기준)
- **고정 외부 접속 (HTTPS / 인터넷 어디서나)**: `https://ddaroqnap.taila3e79a.ts.net/ddipe/`
- **Tailscale 사설망 접속**: `http://100.113.126.77:8088`
- **내부망 (같은 Wi-Fi / iPad 1세대 호환)**: `http://192.168.0.23:8088`

## 주요 특징
1. **NewPipe v0.29.3 듀얼 스트림 추출 엔진**
   - `VISIONOS (1.04)` InnerTube 추출기: 240p ~ 1080p HD HLS 스트리밍 및 128kbps M4A 오디오 추출
   - `ANDROID (20.10.38)` 호환 추출기: H.264 Baseline + AAC 단일 프로그레시브 `360p MP4` 제공
2. **iPad 1세대 (iOS 5.1.1) 완벽 대응**
   - TLS 1.0 한계를 우회하기 위해 **썸네일, 아바타, MP4/M4A 미디어(HTTP 206 Partial Content), HLS 세그먼트 전체를 DDipe 서버가 로컬 HTTP로 프록시 중계**
   - 100% 순수 ES3/ES5 JavaScript 및 WebKit 534 호환 클래식 레이아웃 적용
   - `72x72` / `144x144` `apple-touch-icon-precomposed` 지원으로 홈 화면에 앱처럼 추가 가능
3. **NewPipe 핵심 기능 완비**
   - **배경 오디오 전용 모드**: 화면을 끄거나 백그라운드에서 음악/팟캐스트만 재생
   - **5대 탭**: 인기(급상승/음악/라이브/뉴스/게임/팟캐스트), 새 소식(구독 RSS 피드), 구독, 북마크, 시청 기록
   - **NewPipe 호환 백업**: 안드로이드 NewPipe 앱의 `subscriptions.json` 가져오기 / 내보내기 100% 호환
   - **MP4 비디오 / M4A 오디오 직접 다운로드**, 연속 재생, 배속 조절, 챕터 이동, 댓글 열람

## 실행 및 배포 관리 (QNAP NAS 기준)
```bash
# QNAP NAS 원클릭 배포 및 외부 HTTPS(Tailscale Funnel) 활성화
./deploy_qnap.sh

# QNAP Container Station / Docker Compose 직접 실행
docker compose up -d --build
```
