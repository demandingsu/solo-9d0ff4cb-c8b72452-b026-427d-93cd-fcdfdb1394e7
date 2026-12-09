# 长幅图纸逐行扫描预览

值班员在长幅图纸上传过程中，先看**已到达的扫描行**以便及早发现走纸歪斜。
服务端是一个增量 PNG 解析器：IDAT 数据边到边解压、反过滤，像素行一凑齐就
通过 SSE 推给页面；**即使当前数据块的 CRC 校验值还没收到，已到齐的像素行照样
可看且与原图逐字节一致**。

## 约束与行为

- 只接受**非隔行、8 位灰度** PNG，且全图只允许 `IHDR` / `IDAT` / `IEND` 三种块。
- 正常停传：已到齐的像素行保留可翻看，像素与原图一致，不依赖块 CRC 是否到达。
- 续传：同一上传会话继续 POST 剩余分片，末片带 `end=1` 触发整图核验。
- 正式下载通道 `/api/archive` 始终提供**当前**已核验归档图；每次整图核验通过都
  提交为一个新版本（`v1`、`v2`……），并给出指向该版本的下载 / 续下载链接：
  - `/api/archive/<版本>` 用 HTTP **单段 `Range`** 接着取同一张 PNG 的原始字节，
    例：`Range: bytes=<已收字节>-`，支持 `206` / `Content-Range` / `If-Range`；
  - 续下载链接只对**最近两版**有效；更早的版本返回 `410 Gone` 并提示过期，
    客户端应从当前版本重新开始；
  - 新图可在旧图下载进行时归档；正在传输的旧版本下载可以自然传完，结束后
    才回收该版本占用的磁盘空间。
- **崩溃一致性**：版本文件先完整落盘并 `fsync`，再用 `manifest.json` 的原子替换
  作为唯一提交点；`/api/upload?end=1` 的 `200` 响应在提交之后才返回。换图途中
  强停进程，重启后当前图与仍有效的续下载链接都来自同一份已提交状态，已确认的
  新归档不会退回上一版；提交前留下的孤儿版本文件会被清理。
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
  restart_check.py     换图途中强停后重启的一致性与过期链接自检
samples/                 演示样图（由生成脚本产出）
run.py                   隔离模式启动入口
Dockerfile / docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

归档版本与 `manifest.json` 持久化在命名卷 `sheet-data`（容器内 `/data`）。
首次启动会用 `samples/seed.png` 建为初始版本 `v1`；重启后按 `manifest.json`
恢复当前版本，除非该版本文件本身校验失败，才会回退到仍有效的前一版。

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
7. 任何失败后重新选文件即可上传下一张；“正式归档下载”始终可下载当前好图。
8. 归档卡片下方列出当前版与上一版的续下载链接（可复制）；被挤出两版窗口的
   版本标注为已过期，其链接返回 `410`。

## 自检

```bash
# 解析器单元自检（像素一致性、CRC 前出图、各错误路径）
python3 -I tools/unit_check.py

# 端到端自检（需先启动服务，默认打 http://127.0.0.1:8000）
python3 -I tools/selfcheck.py

# 重启一致性自检（自行拉起临时服务，模拟提交后强停与提交前孤儿文件）
python3 -I tools/restart_check.py
```

端到端自检覆盖：完整上传像素逐字节一致、归档原子换图、**精确停在某个 IDAT
块 CRC 只到 2 字节处仍能看行且像素正确**、续传成功、尾块 CRC 失败、魔数错误、
中止截断、块长非法、失败后下一张不受影响，以及**归档版本化**：单段 Range
`206`/`Content-Range`/`If-Range`、两版续下载窗口、过期链接 `410`、`/api/archive`
仍提供当前图。`restart_check.py` 另外覆盖：强停后当前图与续下载链接一致、
已确认新归档不退回、提交前孤儿文件被清理。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 预览页面 |
| POST | `/api/sessions` | 新建上传会话，返回 `session_id` |
| POST | `/api/upload?sid=&end=0\|1&abort=0\|1` | 上传一个分片（带 Content-Length），末片 `end=1` |
| GET | `/api/events?sid=` | SSE：`header` / `row` / `status` / `complete` / `error` |
| GET | `/api/archive?download=0\|1` | 始终返回当前已核验归档图（支持单段 Range） |
| GET | `/api/archive/<版本>[?download=1]` | 不可变版本地址；最近两版可用，更早返回 410；支持单段 Range 续下载 |
| GET | `/api/archive/meta` | 当前版本、最近两版续下载链接、过期版本列表（JSON） |
| GET | `/api/samples/<name>` | 本地演示样图 |
