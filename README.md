# DN-Agent → OpenAI API Bridge

Biến [dn-agent](https://dn-agent.vercel.app) thành một **API tương thích OpenAI** chạy trên máy bạn:
`/v1/models`, `/v1/chat/completions` (stream + không stream), `/v1/completions`.

- Xác thực upstream bằng cookie `dn_session` (+ `dn_csrf` nếu trang có).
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

Cookie được lưu ở `~/.config/dnagent/config.json` với quyền `0600`.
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

### API key = cookie `dn_session`

Mặc định server **lấy chính giá trị cookie `dn_session` làm API key** — không cần đặt khoá riêng.
Client gửi:

```
Authorization: Bearer <giá trị dn_session>
```

Ba cách viết đều được chấp nhận: `Bearer <value>`, `Bearer dn_session=<value>`,
hoặc `Bearer dn_session=<value>; dn_csrf=<value>`.

Muốn dùng khoá riêng thay cookie: `--api-key sk-cua-ban` (chế độ `both` nhận cả hai).
Chỉ nhận một loại: `--key-mode cookie` hoặc `--key-mode static`. Tắt kiểm tra: `--key-mode none`
(không nên dùng khi mở tunnel).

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
- API Key: giá trị cookie `dn_session` (hoặc key tĩnh nếu bạn đặt `--api-key`)
- Model: `dn-agent-flash`, `dn-agent-pro`, `dn-agent-max`, `dn-agent-coder`

Alias sẵn có để client cũ chạy được ngay: `gpt-4o` → `dn-agent-pro`,
`gpt-4o-mini` / `gpt-3.5-turbo` → `dn-agent-flash`, `o1` / `o3` → `dn-agent-max`.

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
| `DN_KEY_MODE` | `both` | `both` = cookie + key tĩnh, `cookie` = chỉ cookie, `static` = chỉ key tĩnh, `none` = không kiểm tra |
| `DN_DEFAULT_MODEL` | `dn-agent-pro` | Model khi client không gửi |
| `DN_TUNNEL` | `none` | `none` / `cloudflare` / `ngrok` |
| `NGROK_AUTHTOKEN` | — | Authtoken ngrok |
| `DN_STATELESS` | `0` | `1` = không nối hội thoại, nhồi lịch sử vào prompt |
| `DN_TIMEOUT` | `300` | Giây chờ tối đa giữa các gói tin |

Lệnh hữu ích:

```bash
.venv/bin/python run.py models          # liệt kê model
.venv/bin/python run.py chat            # chat thử trong terminal
.venv/bin/python run.py chat -m dn-agent-max -s "Trả lời ngắn gọn"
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
| `401 Cookie dn_session không hợp lệ hoặc đã hết hạn` | Cookie sai/hết hạn. Đăng nhập lại trên web, chép cookie mới, chạy `set-cookie`. |
| `403 ... thiếu dn_csrf` | Chép thêm cookie `dn_csrf` (hoặc dán cả chuỗi cookie). |
| `429` | dn-agent giới hạn tần suất, chờ rồi thử lại. |
| `Không mở được tunnel` | Máy chặn DNS/ra ngoài, hoặc mạng công ty chặn. Thử mạng khác; ngrok cần authtoken. |
| `Không mở được cổng 8000` | Cổng đang bị chiếm: `--port 8080`. |
| Client báo base URL sai | Phải có `/v1` ở cuối: `http://127.0.0.1:8000/v1`. |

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
