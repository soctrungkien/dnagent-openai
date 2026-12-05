# DN-Agent → OpenAI API Bridge

Biến [dn-agent](https://dn-agent.vercel.app) thành một **API tương thích OpenAI** chạy trên máy bạn:
`/v1/models`, `/v1/chat/completions` (stream + không stream), `/v1/completions`.

- **API key client gửi lên chính là cookie** `dn_session` — server không lưu cookie nào.
- Hỗ trợ Turnstile solver khi bị Cloudflare chặn.
- CLI màu, có menu, dashboard sống, chat thử ngay trong terminal.
- Mở cổng ra internet bằng **Cloudflare Quick Tunnel** hoặc **ngrok**.
- Chạy trên **Python 3.15** (code cũng chạy được từ 3.10 trở lên).

---

## 1. Cài đặt

### Cách nhanh (Linux/macOS)

```bash
chmod +x start.sh
./start.sh
```

Lần đầu script tự tạo `.venv` bằng `python3.15` (không có thì dùng `python3`) và cài thư viện.

### Cách thủ công

```bash
python3.15 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python run.py
```

Với `uv` (nhanh hơn):

```bash
uv venv --python 3.15 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python run.py
```

Windows: chạy `start.bat`, hoặc

```bat
py -3.15 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run.py
```

---

## 2. Lấy cookie `dn_session`

1. Mở <https://dn-agent.vercel.app> bằng trình duyệt **đã đăng nhập**.
2. Nhấn `F12` → tab **Application** (Chrome/Edge) hoặc **Storage** (Firefox) → **Cookies** → `https://dn-agent.vercel.app`.
3. Chép giá trị của `dn_session`. Nếu có `dn_csrf` thì chép luôn cả hai.

Lưu vào công cụ:

```bash
.venv/bin/python run.py set-cookie
# dán: dn_session=eyJ...; dn_csrf=...
```

Bước này **chỉ cần** khi bạn dùng `--key-mode static` / `none`, hoặc muốn dùng lệnh
`chat` / `check` trong terminal. Chế độ mặc định (`passthrough`) lấy cookie từ API key
của từng request nên **không lưu gì cả**.

Cookie (nếu lưu) nằm ở `~/.config/dnagent/config.json` với quyền `0600`.
**Coi cookie như mật khẩu** — ai có nó là dùng được tài khoản của bạn.

Kiểm tra phiên:

```bash
.venv/bin/python run.py check
```

---

## 3. Chạy server

```bash
# menu màu
.venv/bin/python run.py

# hoặc chạy thẳng
.venv/bin/python run.py serve
.venv/bin/python run.py serve --port 8000 --model dn-agent-pro
.venv/bin/python run.py serve --tunnel cloudflare
.venv/bin/python run.py serve --tunnel ngrok --ngrok-token <TOKEN>
```

Mặc định server nghe `http://127.0.0.1:8000`, nên địa chỉ cho client là:

```
http://127.0.0.1:8000/v1
```

Khi bật tunnel, dashboard in ra địa chỉ công khai dạng:

```
https://ten-ngau-nhien.trycloudflare.com/v1
```

Dùng địa chỉ đó thay cho `127.0.0.1` ở mọi client.

### Tunnel

| Provider | Cần gì | Ghi chú |
|---|---|---|
| `cloudflare` | không cần tài khoản | Tự tải `cloudflared`, URL đổi mỗi lần chạy |
| `ngrok` | authtoken miễn phí | Lấy tại <https://dashboard.ngrok.com/get-started/your-authtoken> |

Binary được tải vào `~/.config/dnagent/bin/` ở lần chạy đầu.

### Proxy — IP xoay, tự lấy list

dn-agent chặn IP datacenter (Vercel checkpoint), nên IP máy chạy bridge rất quan trọng.
Bridge có hai kiểu dùng proxy:

| `--proxy-mode` | Ý nghĩa |
|---|---|
| `off` (mặc định) | đi trực tiếp, không proxy |
| `static` | chỉ dùng mấy proxy khai báo tay (`--proxy`) |
| `auto` | tải danh sách từ `--proxy-list` (URL / file local), lọc con sống, xoay vòng, tự tải lại định kỳ |

Bật nhanh:

```bash
# 1) list proxy online, tự tải + kiểm tra sống + tự làm mới mỗi 10 phút
.venv/bin/python run.py serve --proxy-list https://raw.githubusercontent.com/.../proxy.txt

# 2) hoặc vài proxy cố định
.venv/bin/python run.py serve --proxy 1.2.3.4:8080 --proxy socks5://user:pass@5.6.7.8:1080

# 3) vừa list vừa cố định (list sống thì dùng list, chết thì quay về con tay)
.venv/bin/python run.py serve --proxy-list ./proxies.txt --proxy 1.2.3.4:8080

# kiểm tra trước xem list có bao nhiêu con sống
.venv/bin/python run.py proxy list https://raw.githubusercontent.com/.../proxy.txt
```

**Nguồn list nhận được:**

- file `.txt` mỗi dòng một proxy: `1.2.3.4:8080`, `user:pass@1.2.3.4:8080`,
  `1.2.3.4:8080:user:pass`, `socks5://user:pass@1.2.3.4:1080`, `http://1.2.3.4:8080`
- API JSON (mảng hoặc object chứa mảng): tự nhận các field `ip/host/address`,
  `port`, `username/user`, `password/pass`, `type/protocol`, `proxy/url`
- trang HTML (mấy site list proxy) — tự bóc tag
- scheme thiếu thì lấy `--proxy-scheme` (mặc định `http`)

**Cách chọn proxy:**

| `--proxy-strategy` | Ý nghĩa |
|---|---|
| `sticky` (mặc định) | mỗi phiên (băm `dn_session`) bám một proxy — hội thoại không nhảy IP liên tục |
| `round-robin` | xoay lần lượt từng request |
| `random` | chọn ngẫu nhiên trong số con sống |

Proxy chết giữa phiên thì request đó tự nhảy sang con khác (`--proxy-tries`, mặc định 3 lần),
con lỗi bị đánh dấu và tạm nghỉ 120 giây (sửa trong config: `proxy_cooldown`,
`proxy_max_fail`). Hết sạch proxy sống thì
mặc định đi trực tiếp (`--no-proxy-fallback` để tắt), nên server không chết vì list hỏng.

Kiểm tra sống bằng `--proxy-test-url` (mặc định `https://api.ipify.org?format=json`),
chạy song song `--proxy-concurrency` con một lúc, và có hạn giờ
`--proxy-validate-timeout` — con nào xong trước dùng trước, không phải chờ cả list.

Lệnh quản lý (lưu vào `~/.config/dnagent/config.json`):

```bash
.venv/bin/python run.py proxy status                  # xem mode + bao nhiêu con sống/chết
.venv/bin/python run.py proxy test                    # tải list + kiểm tra lại từ đầu
.venv/bin/python run.py proxy add 1.2.3.4:8080        # thêm proxy cố định
.venv/bin/python run.py proxy list ./proxies.txt      # đặt nguồn list, chuyển mode=auto
.venv/bin/python run.py proxy mode auto|static|off    # đổi chế độ
.venv/bin/python run.py proxy remove all              # xoá hết
```

Proxy SOCKS4/5 cần thêm thư viện:

```bash
.venv/bin/pip install aiohttp-socks
```

HTTP/HTTPS proxy thì không cần gì thêm. Máy chưa cài `aiohttp-socks` thì proxy socks
trong list bị bỏ qua (server vẫn chạy), `proxy status` ghi rõ `bỏ N socks` và
`/health` trả `proxy.socks_support: false`.

Lưu ý thật: proxy free trong list công khai chết rất nhanh và nhiều con bị dn-agent chặn
luôn, nên để `--proxy-refresh 600` (mặc định) cho nó tự làm mới, và nên trộn list free
với 1–2 proxy trả tiền (`--proxy`) làm chỗ dựa.

### API key = cookie `dn_session` (không lưu)

Mặc định (`--key-mode passthrough`): **API key client gửi lên chính là cookie**.
Server không lưu cookie, mỗi request dùng đúng cookie của người gửi.

```
Authorization: Bearer <giá trị dn_session>
```

Ba cách viết đều được:

```
Bearer eyJhbGci...
Bearer dn_session=eyJhbGci...
Bearer dn_session=eyJhbGci...; dn_csrf=abc...; cf_clearance=...
```

Chỉ cần `dn_session` là đủ: bridge tự xin `dn_csrf` cho đúng phiên đó
(qua `GET /api/auth/session`, giữ lại 30 phút) rồi gửi kèm cả cookie `dn_csrf`
lẫn header `X-CSRF-Token` — đúng kiểu trình duyệt làm, nên `POST /api/chat`
không còn bị 403 *thiếu CSRF*.

Nếu key có sẵn `dn_csrf` thì bridge dùng luôn giá trị đó. Có `cf_clearance` thì
gửi kèm để qua Cloudflare.

Các chế độ khác:

| `--key-mode` | Client gửi gì | Cookie upstream |
|---|---|---|
| `passthrough` (mặc định) | Bearer = cookie | lấy từ chính token |
| `static` | Bearer = `--api-key` | lấy từ cookie đã lưu (`set-cookie`) |
| `both` | `--api-key` hoặc Bearer = cookie | key tĩnh → cookie đã lưu; token khác → chính token |
| `none` | không kiểm tra | cookie đã lưu |

Cache hội thoại và cache model được tách theo từng phiên (băm `dn_session`),
nên nhiều người dùng chung một server không bị lẫn ngữ cảnh của nhau.

### User-Agent

Mặc định:

```
Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36
```

Đổi bằng `--user-agent "..."` hoặc `DN_USER_AGENT`. Client có thể ghi đè cho từng request
bằng header `X-DN-User-Agent`.

### Turnstile / Cloudflare challenge

Tích hợp sẵn cầu nối tới [Turnstile-Solver](https://github.com/Theyka/Turnstile-Solver).

1. Cài và chạy solver (máy có trình duyệt):

```bash
git clone https://github.com/Theyka/Turnstile-Solver
cd Turnstile-Solver
pip install -r requirements.txt
python -m patchright install chromium
python api_solver.py --headless --useragent "Mozilla/5.0 ... Chrome/158.0.0.0 ..." --port 5000
```

2. Chạy bridge trỏ tới solver:

```bash
python run.py serve --turnstile challenge --turnstile-solver http://127.0.0.1:5000
```

- `challenge` (mặc định): chỉ giải khi dn-agent trả 403/429/503 kèm dấu hiệu Cloudflare,
  rồi gửi lại kèm token.
- `always`: giải trước mọi request (chậm hơn, chỉ dùng khi API bắt buộc).
- `off`: tắt hoàn toàn.

Sitekey lấy tự động từ `/api/auth/session` (`turnstileSiteKey`); muốn cố định thì
`--turnstile-sitekey 0x...`.

Token được gửi ở cả `cf-turnstile-response` và `X-Turnstile-Token`.

Lưu ý thực tế: solver trả **token**, không trả `cf_clearance`. Nếu Cloudflare chặn ở tầng
IP/bot-management (trang "Just a moment", không phải widget Turnstile), cách chắc ăn nhất
vẫn là dùng cookie `cf_clearance` lấy từ trình duyệt — dán nó vào API key cùng với `dn_session`.

---

## 4. Dùng với client OpenAI

### Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="<giá_trị_cookie_dn_session>",
)

resp = client.chat.completions.create(
    model="dn-agent-pro",
    messages=[{"role": "user", "content": "Xin chào"}],
)
print(resp.choices[0].message.content)

for chunk in client.chat.completions.create(
    model="dn-agent-pro",
    messages=[{"role": "user", "content": "Kể chuyện ngắn"}],
    stream=True,
):
    print(chunk.choices[0].delta.content or "", end="")
```

### curl

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer <giá_trị_cookie_dn_session>" \
  -H "Content-Type: application/json" \
  -d '{"model":"dn-agent-pro","messages":[{"role":"user","content":"Xin chào"}]}'
```

### App khác (NextChat, Cherry Studio, LobeChat, Chatbox…)

- Provider: **OpenAI**
- Base URL: `http://127.0.0.1:8000/v1` (hoặc `https://....trycloudflare.com/v1`)
- API Key: giá trị cookie `dn_session` (dán thẳng vào ô API key của app)
- Model: xem bảng dưới.

### Danh sách model

Mỗi mức suy luận là một model riêng (bridge tự gửi kèm `reasoning` cho dn-agent):

| ID | Tên | Upstream | Suy luận |
|---|---|---|---|
| `dn-agent-flash` | DN-AGENT Flash | flash | — |
| `dn-agent-pro-low` | DN-AGENT Pro low | pro | low |
| `dn-agent-pro-medium` | DN-AGENT Pro medium | pro | medium |
| `dn-agent-pro-high` | DN-AGENT Pro high | pro | high |
| `dn-agent-pro-maximum` | DN-AGENT Pro maximum | pro | maximum |
| `dn-agent-max-low` | DN-AGENT Max low | max | low |
| `dn-agent-max-medium` | DN-AGENT Max medium | max | medium |
| `dn-agent-max-high` | DN-AGENT Max high | max | high |
| `dn-agent-max-maximum` | DN-AGENT Max maximum | max | maximum |

Tên viết hoa/khoảng trắng cũng nhận: `DN-AGENT Pro low`, `DN-AGENT Max Maximum`,
`dn_agent_pro_high` đều được chuẩn hoá. Body có `reasoning` hoặc `reasoning_effort`
thì giá trị đó được ưu tiên hơn mức gắn với tên model.

Alias cũ vẫn chạy: `gpt-4o` → `dn-agent-pro-medium`, `gpt-4o-mini` / `gpt-3.5-turbo`
→ `dn-agent-flash`, `o1` → `dn-agent-max-high`, `o3` → `dn-agent-max-maximum`.
`dn-agent-pro`, `dn-agent-max`, `dn-agent-coder` vẫn được chấp nhận (không hiện trong `/v1/models`).

---

## 5. Cấu hình

Ưu tiên: **tham số dòng lệnh → biến môi trường → `~/.config/dnagent/config.json`**.
Có thể đặt trong `.env` cạnh project (xem `.env.example`).

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `DN_SESSION_COOKIE` | — | Chuỗi cookie, vd `dn_session=...; dn_csrf=...` |
| `DN_CSRF` | — | Riêng giá trị `dn_csrf` nếu muốn tách |
| `DN_BASE_URL` | `https://dn-agent.vercel.app` | Đổi upstream nếu domain khác |
| `DN_HOST` | `127.0.0.1` | Địa chỉ nghe |
| `DN_PORT` | `8000` | Cổng |
| `DN_API_KEY` | trống | Key tĩnh tuỳ chọn (mặc định dùng cookie làm key) |
| `DN_KEY_MODE` | `passthrough` | `passthrough` = token client gửi là cookie, `static` = chỉ key tĩnh, `both` = cả hai, `none` = không kiểm tra |
| `DN_USER_AGENT` | Chrome 158 (Windows) | User-Agent gửi lên dn-agent |
| `DN_TURNSTILE_MODE` | `challenge` | `off` / `challenge` / `always` |
| `DN_TURNSTILE_SOLVER` | `http://127.0.0.1:5000` | URL Turnstile-Solver |
| `DN_TURNSTILE_SITEKEY` | trống | Để trống thì tự lấy từ phiên |
| `DN_TURNSTILE_URL` | base URL | Trang chứa Turnstile |
| `DN_DEFAULT_MODEL` | `dn-agent-pro-medium` | Model khi client không gửi |
| `DN_TUNNEL` | `none` | `none` / `cloudflare` / `ngrok` |
| `NGROK_AUTHTOKEN` | — | Authtoken ngrok |
| `DN_STATELESS` | `0` | `1` = không nối hội thoại, nhồi lịch sử vào prompt |
| `DN_TIMEOUT` | `300` | Giây chờ tối đa giữa các gói tin |
| `DN_PROXY_MODE` | `off` | `off` / `static` / `auto` |
| `DN_PROXY` | trống | Danh sách proxy cố định, cách nhau dấu phẩy |
| `DN_PROXY_LIST` | trống | Nguồn list (URL hoặc file), cách nhau dấu phẩy |
| `DN_PROXY_STRATEGY` | `sticky` | `sticky` / `round-robin` / `random` |
| `DN_PROXY_SCHEME` | `http` | Scheme cho dòng list không ghi scheme |
| `DN_PROXY_VALIDATE` | `1` | `0` = không kiểm tra sống (nhanh hơn, nhiều con chết) |
| `DN_PROXY_TEST_URL` | `https://api.ipify.org?format=json` | URL kiểm tra proxy |
| `DN_PROXY_TIMEOUT` | `8` | Giây timeout mỗi lần kiểm tra / kết nối proxy |
| `DN_PROXY_CONCURRENCY` | `40` | Số proxy kiểm tra song song |
| `DN_PROXY_VALIDATE_TIMEOUT` | `60` | Giây tối đa cho một đợt kiểm tra (con nào xong dùng trước) |
| `DN_PROXY_REFRESH` | `600` | Giây giữa hai lần tự tải lại list, `0` = tắt |
| `DN_PROXY_TRIES` | `3` | Số proxy thử cho một request trước khi bỏ |
| `DN_PROXY_FALLBACK` | `1` | `0` = hết proxy sống thì báo lỗi thay vì đi trực tiếp |

Lệnh hữu ích:

```bash
.venv/bin/python run.py models          # liệt kê model
.venv/bin/python run.py chat            # chat thử trong terminal
.venv/bin/python run.py chat -m dn-agent-max -s "Trả lời ngắn gọn"
.venv/bin/python run.py check-api --api-key <dn_session>   # kiểm tra đúng luồng server
.venv/bin/python run.py proxy test                        # tải list proxy + kiểm tra sống
```

---

## 6. API hỗ trợ

| Endpoint | Ghi chú |
|---|---|
| `GET /v1/models` | Danh sách model (lấy từ dn-agent, lỗi thì dùng danh sách mặc định) |
| `POST /v1/chat/completions` | `stream: true/false`, `stream_options.include_usage` |
| `POST /v1/completions` | Chuyển `prompt` thành một message |
| `GET /health` | Trạng thái server, không cần API key |

**Được dùng:** `model`, `messages`, `stream`, `stream_options.include_usage`,
`reasoning_effort` (`low`/`medium`/`high`), `reasoning`.

**Bỏ qua (dn-agent không nhận):** `temperature`, `top_p`, `max_tokens`,
`presence_penalty`, `frequency_penalty`, `stop`, `tools`/`tool_choice`, `response_format`.
Gửi lên cũng không lỗi, chỉ là không có tác dụng.

**Ảnh:** chưa hỗ trợ qua API này. Nội dung dạng `image_url` sẽ trả `400`.

### Hội thoại nhiều lượt

dn-agent giữ lịch sử theo `conversationId`. Cầu nối này tự ghép các request
OpenAI rời rạc thành một hội thoại:

- Client gửi đủ `messages` như bình thường.
- Nếu phần lịch sử khớp với lượt trước, chỉ câu mới được gửi lên và `conversationId` được tái sử dụng.
- Nếu không khớp (client sửa lịch sử, đổi máy, khởi động lại…), lịch sử được nhồi vào
  phần đầu của prompt để model vẫn hiểu ngữ cảnh.

Muốn tắt hoàn toàn việc tái sử dụng: `--stateless` hoặc `DN_STATELESS=1`.

---

## 7. Tối ưu hiệu năng

- **Giữ nóng kết nối**: pool 64 kết nối, keep-alive 120s, cache DNS 10 phút, và gọi warm-up
  `/api/status` ngay khi khởi động — request đầu không phải bắt tay TLS lại.
- **Thử lại thông minh**: 502/503/504 hoặc timeout được thử lại tối đa 3 lần (backoff 0,35s → 0,7s)
  *trước khi* gửi byte nào cho client, nên client không thấy lỗi vặt.
- **Đóng gói SSE một lần**: phần đầu của mỗi chunk (`id`, `object`, `created`, `model`) được
  mã hoá sẵn, mỗi delta chỉ nối thêm một đoạn JSON nhỏ — ít CPU và ít cấp phát hơn.
- **Cache danh sách model 5 phút** và cache `conversationId` theo lịch sử hội thoại.
- **Theo dõi TTFT**: mỗi request có `X-Request-Id`, log ghi `first 0.32s · 2.1s` để biết
  độ trễ token đầu và tổng thời gian.
- **Đọc đệm 64KB** từ upstream, giảm số lần gọi hệ thống khi stream dài.

---

## 8. Lỗi thường gặp

| Hiện tượng | Nguyên nhân / cách xử lý |
|---|---|
| `401 Gửi API key chính là cookie dn_session` | Chưa gửi Bearer token. Header phải là `Authorization: Bearer <dn_session>`. |
| `401 Cookie dn_session không hợp lệ hoặc đã hết hạn` | Cookie sai/hết hạn. Đăng nhập lại trên web, chép cookie mới. |
| `403 ... Cloudflare/Turnstile` | Bật solver (`--turnstile challenge`) hoặc thêm `cf_clearance` vào cookie. |
| `403 ... thiếu dn_csrf` | Bản ≥ 1.4.0 tự lấy `dn_csrf`; nếu vẫn lỗi, dán cả chuỗi cookie vào key. Kiểm tra bằng `python run.py check-api --api-key <key>`. |
| `429` | dn-agent giới hạn tần suất, chờ rồi thử lại. |
| `Không mở được tunnel` | Máy chặn DNS/ra ngoài, hoặc mạng công ty chặn. Thử mạng khác; ngrok cần authtoken. |
| `Không mở được cổng 8000` | Cổng đang bị chiếm: `--port 8080`. |
| Client báo base URL sai | Phải có `/v1` ở cuối: `http://127.0.0.1:8000/v1`. |
| Chat trong CLI chạy được nhưng gọi API thì lỗi | Thường là thiếu `dn_csrf` khi key chỉ có `dn_session` — bản ≥ 1.4.0 đã tự lấy. Chạy `python run.py check-api --api-key <key>` để thấy tắc ở bước nào. |
| Key là chuỗi dài kết thúc bằng `=` vẫn bị 401 | Bản ≥ 1.4.0 nhận đúng giá trị `dn_session` có padding `=`; bản cũ cắt nhầm thành chuỗi cookie. |

---

## 9. Cấu trúc

```
dnagent-openai/
├── run.py                 # chạy không cần cài
├── start.sh / start.bat
├── dnagent/
│   ├── cli.py             # menu, serve, chat, models
│   ├── server.py          # HTTP server OpenAI-compatible
│   ├── upstream.py        # client gọi dn-agent (cookie, NDJSON)
│   ├── convert.py         # map request/response + cache hội thoại
│   ├── turnstile.py       # cầu nối Turnstile-Solver
│   ├── tunnel.py          # cloudflared / ngrok
│   ├── ui.py              # banner, dashboard rich
│   ├── stats.py
│   └── config.py
├── tools/mock_upstream.py # mock để test không cần cookie
└── tests/
```

Chạy test:

```bash
.venv/bin/python -m pytest -q
```

---

## 10. Lưu ý

- Công cụ chỉ dùng **phiên đăng nhập của chính bạn**, không vượt qua giới hạn nào của dn-agent.
  Mọi giới hạn/giá gói của tài khoản vẫn do dn-agent áp dụng.
- Cookie hết hạn thì mọi request trả `401` — cập nhật lại là xong.
- Khi mở tunnel, API key mặc định chính là cookie — nghĩa là ai có link **và** cookie mới gọi được.
  Nếu muốn tách quyền, đặt `--api-key` riêng và `--key-mode static`.
