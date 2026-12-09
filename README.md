# 长幅图纸逐行扫描预览

值班员在长幅图纸上传过程中，先看**已到达的扫描行**以便及早发现走纸歪斜。
服务端是一个增量 PNG 解析器：IDAT 数据边到边解压、反过滤，像素行一凑齐就
通过 SSE 推给页面；**即使当前数据块的 CRC 校验值还没收到，已到齐的像素行照样
可看且与原图逐字节一致**。

## 约束与行为

- 只接受**非隔行、8 位灰度** PNG，且全图只允许 `IHDR` / `IDAT` / `IEND` 三种块。
- 正常停传：已到齐的像素行保留可翻看，像素与原图一致，不依赖块 CRC 是否到达。
- 续传：同一上传会话继续 POST 剩余分片，末片带 `end=1` 触发整图核验。
- 正式下载通道 `/api/archive` 始终提供**上一张**已核验归档图；只有新图整张
  核验通过后，才用 `os.replace` **原子换图**，换图瞬间下载也不会读到半成品。
- 以下情况页面说明原因、**撤下本次预览**，且不影响归档图与下一张上传：
  - 魔数错误 `bad_magic`
  - 块类型 / 块长度非法 `illegal_chunk`
  - 块校验失败 `crc_failed`（含尾块 IEND CRC 损坏）
  - 文件截断 `truncated`
  - 不支持的图像格式 `unsupported`

## 目录结构

```
app/
  png_parser.py   增量 PNG 状态机（魔数/块/CRC/解压/五种行反过滤）
  server.py       标准库 HTTP 服务：分片上传、SSE、归档原子换图
  web/            前端页面（canvas 逐行渲染、暂停/继续/中止）
tools/
  generate_samples.py  生成本地演示样图
  unit_check.py        解析器单元自检
  selfcheck.py         对运行中服务的端到端自检
samples/                 演示样图（由生成脚本产出）
run.py                   隔离模式启动入口
Dockerfile / docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

归档图持久化在命名卷 `sheet-data`（容器内 `/data`）。首次启动会用
`samples/seed.png` 作为初始“上一张归档图”。

## 本地直接运行（仅需 Python 3.11+，无第三方依赖）

```bash
python3 -I tools/generate_samples.py        # 生成样图
python3 -I run.py                           # 启动，默认 :8000
```

## 演示步骤

1. 打开页面，在“每片字节”填 `128`、“片间延迟”填 `120`（放慢传输）。
2. 选择 `drawing.png`，点“开始上传”，观察扫描行逐行出现。
3. 上传到一半点“暂停”——已到行仍可在框内滚动翻看；状态条提示当前块 CRC
   未到也不影响展示。点“继续”完成上传，归档图随后切换。
4. 选 `drawing-bad-crc.png` 上传：尾块 IEND 校验失败，页面报错并撤下预览。
5. 选 `bad-magic.png` 上传：提示魔数错误并撤下预览。
6. 上传 `drawing.png` 中途点“中止（模拟截断）”：按截断处理并撤下预览。
7. 任何失败后重新选文件即可上传下一张；“正式归档下载”始终可下载上一张好图。

## 自检

```bash
# 解析器单元自检（像素一致性、CRC 前出图、各错误路径）
python3 -I tools/unit_check.py

# 端到端自检（需先启动服务，默认打 http://127.0.0.1:8000）
python3 -I tools/selfcheck.py
```

端到端自检覆盖：完整上传像素逐字节一致、归档原子换图、**精确停在某个 IDAT
块 CRC 只到 2 字节处仍能看行且像素正确**、续传成功、尾块 CRC 失败、魔数错误、
中止截断、块长非法、失败后下一张不受影响。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 预览页面 |
| POST | `/api/sessions` | 新建上传会话，返回 `session_id` |
| POST | `/api/upload?sid=&end=0|1&abort=0|1` | 上传一个分片（带 Content-Length），末片 `end=1` |
| GET | `/api/events?sid=` | SSE：`header` / `row` / `status` / `complete` / `error` |
| GET | `/api/archive?download=0|1` | 始终返回上一张核验通过的归档图 |
| GET | `/api/samples/<name>` | 本地演示样图 |
