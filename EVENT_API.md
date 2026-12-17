# 事件推送接口（Windows 识别程序 → Muse 接收端）

识别程序把事件 POST 到 `config.json` 里 `push.url` 配置的地址
（预期是 Muse 在 Tailscale 内网里的接收端），Muse 再转发微信通知。
接收端不在本包内，另行实现；本文是双方约定。

## 请求

- 方法：`POST`
- Content-Type：`multipart/form-data`
- 请求头：`X-Token: <config.json 里 push.token 的值>`（token 为空时不带此头）
- 表单字段：
  - `payload`：JSON 字符串，见下
  - `screenshot`：JPEG 文件（可选，entry / exit / long_stay / defecation_suspected 带）
  - `video`：MP4 文件（可选，仅 defecation_suspected 带，H.265 编码、无音频）

## payload 字段

```json
{
  "event_id": "9f2c1a4b8e7d4c5a9b0a1f2e3d4c5b6a",
  "type": "entry",
  "timestamp": "2026-12-16T02:10:00+08:00",
  "detail": "",
  "entry_time": "2026-12-16T02:09:48+08:00",
  "confirm_time": "2026-12-16T02:10:00+08:00",
  "exit_time": null,
  "duration_sec": 0.0,
  "digging_score": 0.0,
  "suspected_defecation": false,
  "merged_returns": 0
}
```

| 字段 | 说明 |
|---|---|
| `event_id` | 一次如厕的唯一 ID（offline/online 为独立 ID）。接收端用 `event_id + type` 幂等去重 |
| `type` | `entry` 进盆确认 / `exit` 出盆确认 / `defecation_suspected` 疑似拉屎（带高清视频）/ `long_stay` 停留超 8 分钟 / `offline` 拉流中断 / `online` 拉流恢复 |
| `timestamp` | 事件产生时间，ISO 8601 带时区 |
| `entry_time` | 猫首次进入 ROI 的时间（进盆时间以它为准） |
| `confirm_time` | 连续停留满 12 秒、确认进盆的时间 |
| `exit_time` | 猫最后离开 ROI 的时间（exit 事件才有） |
| `duration_sec` | 停留时长（秒，exit 事件才有最终值） |
| `digging_score` | 0~1 刨砂运动评分均值 |
| `suspected_defecation` | 是否疑似拉屎（停留≥90 秒或刨砂评分≥0.55） |
| `merged_returns` | 45 秒内回盆合并的次数 |
| `detail` | offline/online 的补充说明，其余为空 |

一次典型如厕的事件顺序：`entry`（带 480P 截图）→ `exit`（带截图和时长）
→ 若疑似拉屎，再发 `defecation_suspected`（带截图和高清视频）。

## 响应与重试

- 接收端返回任意 2xx 即视为送达，识别程序删除本地队列项。
- 非 2xx、超时或连不上：事件留在本地 `data/outbox/` 排队，
  按 15 秒起、指数退避、最长 15 分钟间隔重试，程序重启后继续发。
- `push.url` 未配置时事件只排队不发送，配好后自动补发。
- 截图/视频文件在排队期间保留在 `data/screenshots/`、`data/videos/`，
  接收端应在收到后自行保存副本，不要假设 Windows 端长期保留（默认保留 30 天）。
