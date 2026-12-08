# reqdump

一个用来**看清任意 HTTP 请求到底发了什么**的单文件小服务。收到请求就原样回显，同时记进历史，附带一个可视化查看页面。

零依赖、单文件、只用 Python 标准库。

```
python server.py            # 默认 0.0.0.0:666
python server.py 8080       # 换个端口
```

## 端点

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/get_test` | 任意 | 回显请求全部内容（JSON） |
| `/post_test` | 任意 | 同上 |
| `/history` | GET | 历史页面，逐条折叠展开、JSON 高亮 |
| `/history.json` | GET | 历史原始 JSON 数组 |
| `/history/clear` | POST | 清空历史 |
| `/favicon.ico` | GET | 204 |

除上表路径外的任意路径用任意方法请求，也会被回显记录（方便随手测）。

## 回显内容

```json
{
  "ok": true,
  "received": {
    "time": "2026-12-08 16:27:01.123 +08:00",
    "method": "POST",
    "path": "/post_test",
    "raw_path": "/post_test?from=curl",
    "http_version": "HTTP/1.1",
    "remote_ip": "127.0.0.1",
    "client": "127.0.0.1:54321",
    "forwarded_for": "",
    "query_string": "from=curl",
    "query": {"from": "curl"},
    "headers": { "...全部请求头..." },
    "cookies": {"sid": "abc123"},
    "content_type": "application/json",
    "body_length": 42,
    "body": {"k": "v"},
    "record_size": 1050,
    "id": 12
  }
}
```

请求体按 `Content-Type` 智能解析：

- `application/json` → 结构化 JSON
- `x-www-form-urlencoded` → 键值字典
- `multipart/form-data` → 字段字典（文件只记字节数）
- 纯文本 → `{"_raw_text": "..."}`
- 非 UTF-8 二进制 → `{"_binary_base64": "..."}`

响应头带 `X-Reqdump-Id`，标明该请求落在历史里的序号。

## 两条硬限制

| 限制 | 值 | 超限行为 |
| --- | --- | --- |
| 历史条数 | 最多 100 条 | 超出后最旧的被挤出 |
| 单条记录体积 | 最长 500,000 字节 | **直接忽略**：不记录、不回显、不出现在页面，响应 413 |

限制的是**整条记录**序列化后的字节数（含请求头、Cookie、路径），不只是 body。恰好 500,000 字节会被接受，再多 1 字节即丢弃。

超限响应：

```json
{
  "ok": false,
  "ignored": true,
  "reason": "record too large",
  "limit_bytes": 500000,
  "received_bytes": 900001,
  "hint": "请求未记录，也不会出现在 /history 中"
}
```

超限时仍会把请求体抽干再响应，避免 keep-alive 连接错位。

## 数据存放在哪

只有一个文件：与 `server.py` 同目录的 `history.json`。每收到一个请求就整份覆写一次；启动时读回，最多 100 条。同时内存里保留一份 `deque(maxlen=100)`。

数据**不离开本机**，没有数据库、没有外部上报。

## `/history` 页面

- 深色主题，一行一条：`#序号`、方法徽章（GET 绿 / POST 黄 / 其它紫）、路径、时间、来源 IP、体积
- 点开分区显示：请求行 / 查询参数 / 请求头 / Cookie / 请求体
- 请求体是手写的 JSON 高亮渲染（不是塞进 `<pre>` 的纯文本），缩进层级保留
- 单字段超过 4000 字符时截断并标注总长度；点「复制该请求原始 JSON」可取全文
- `?expand=last` 展开最新一条，`?expand=all` 全展开，`#req-12` 锚点定位并展开指定一条

## 顺手能用的小细节

- CORS 全开，`OPTIONS` 返回 204，浏览器里直接跨域调不受阻
- 支持 `Transfer-Encoding: chunked`
- 局域网内其他设备可直接访问 `http://<本机IP>:666/history`
- 终端里实时打印访问日志

## 用途

第三方回调（微信支付、Stripe、GitHub webhook）到底发了什么、签名头长什么样；对接方说"我发了"但你不知道字段拼写；前端跨域请求到底带了哪些头。这类"我要先看一眼"的场景。

不适合当作生产环境的正式接收端：没有鉴权、没有持久化数据库、历史只留 100 条、数据是明文落在本机。

## 许可

MIT
