# Secure 3D Render API

## 目录与入口

安装开发包请执行 python -m pip install -e ".[test]"。src/workshop_api/ 下 main.py 注册路由，schemas.py 定义请求，auth.py 校验身份，render_client.py 调用渲染服务，assets.py 处理资产，generation.py 管理生成任务，store.py 对接存储。tests/ 需配合独立测试 Worker。

Python 3.14，独立虚拟环境安装 requirements.txt。先启动 Render，再启动 API。开发时只监听 127.0.0.1，不对局域网开放。

```powershell
python -m pip install -r requirements.txt
$env:LOCAL_DEMO='1'
# WORKER_TOKEN 与 Render 进程一致，从同一父终端继承
python -m uvicorn --app-dir src workshop_api.main:app --host 127.0.0.1 --port 8920
```

演示用 .local 下的 SQLite 和文件对象。正式模式禁止 LOCAL_DEMO，配置 DATABASE_URL、MINIO_ENDPOINT（不含协议，HTTPS）、MINIO_BUCKET、MINIO_ACCESS_KEY、MINIO_SECRET_KEY、RENDER_URL、WORKER_TOKEN 和 GATEWAY_TOKEN。预建私有桶。仅允许受信网关调用，覆盖外来身份头，注入 X-Gateway-Token、X-Workshop-Project（YYYY/team/project）、X-Workshop-Role（editor 或 judge）。网关负责 SSO、请求体限制、速率限制及审计。当前实现未做企业联调。

## HTTP

变更请求带 X-Workshop: 1。GET /api/state 返回资产、节点和 revision。POST /api/upload 用 multipart(file,name,revision)。POST /api/edit 接收 revision、action 和参数，支持 add/remove/pose/resize/rename/undo/redo/submit。实例 ID 用于 pose/remove，资产 ID 用于 add/resize/rename。POST /api/frame 传 revision、view、span、center 和可选 selected、points。0/1/2 个归一化点分别为渲染、拾取、量测。GET /api/preview/{id}/{view} 首次按需生成，后续复用。视角 iso/front/top/right/left/back。前端无模型下载路由。

## 内部 AI 适配契约（需与部署方对齐）

设置 AI_URL 与 AI_TOKEN，服务端附带 Bearer 和 X-Project。未配置时返回 503。上游仅接收选定帧，浏览器不上传整段视频。

| 请求 | 响应 |
|---|---|
| POST /segment，frame 为 JPEG Base64，points 为 x,y,positive 数组 | maskId、maskPng 灰度 PNG Base64。上游保存同一帧与掩膜绑定 |
| POST /reconstruct，maskId、requestId | jobId |
| POST /generate，prompt、requestId | jobId |
| GET /jobs/{jobId} | status 为 queued/running/succeeded/failed |
| GET /jobs/{jobId}/model | 图像任务返回独立 GLB，文本任务可返回 GLB、URDF 或含单个 URDF 及 STL、OBJ、静态 DAE 或 PLY 的 ZIP。由 API 归档源文件并调用 Render 转换 |

前端通过 /api/segment、/api/generate、/api/jobs、/api/jobs/{本地ID}/sync 使用。外部标识不用于拼接浏览器 URL。生产上线前将慢调用移出写事务，补偿失败任务、确认幂等和超时规则。

测试需运行 Render，使用隔离的本地目录，取消生产存储环境变量。执行 python -m pip install pytest 和 python -m pytest -q。

## 交互预览

先升级 Render，再升级 API 和前端。上传 GLB、URDF、含 STL、OBJ、静态 DAE 或 PLY 的 URDF ZIP，或生成、校准、提交快照时，在保存完整 model.glb 的同一次请求中尝试生成 interaction.glb。副本摘要保存在项目内部，浏览器仅获取 PNG。既有资产继续使用原件，重新校准后生成副本。

POST /api/frame 在拖动环视时传 interactive=true，旋转实例的 previewRotation 自动启用。带 points 的请求始终使用完整模型。松手重绘省略 interactive。副本缺失或摘要不符时使用原件，提交导出只读原件。生成同步占用 Worker，高面数模型上线前需复测导入时延。


## 浏览器 API 约定

/api 的 JSON 成功响应为 `{"code":0,"message":"Success","data":{}}`。业务错误仍使用 HTTP 200，code 使用对应 HTTP 语义的非零整数，message 为默认英文提示，data 为 null。调用方先检查 HTTP 状态，再检查 code。权限校验失败返回 HTTP 401，路由或外层网关失败保留 404、405、502 等。PNG 成功响应仍为图片。内部 Worker 和 AI 服务各自遵循原协议。

单次 multipart 上传一个 file。无外部依赖可直接传 .urdf，含引用时将一个已展开的 URDF 与依赖按原路径压成 ZIP。图像或视频重建返回 GLB。文字生成可直接返回 URDF、URDF ZIP 或 GLB，服务端保留原始机器人定义和网格，并构建静态预览。

## 模块边界与提交前检查

main.py 装配应用、错误响应和中间件。routes/catalog.py 对接模型库，routes/drafts.py 对接编辑帧和保存，routes/legacy.py 保留旧版协议。scenes.py 负责版本引用、归档和场景解析。新增路由依赖服务模块，服务不反向导入 main。生成任务沿用 generation.install。

使用 python -m pip install -e ".[test]" 安装开发依赖。提交前执行 ruff check src tests、ruff format --check src tests 和 python -m pytest -q。Ruff 检查导入顺序、未定义名称和基本风格。测试所需环境见本仓库说明，完整联调从 Render 执行 python -m benchmarks.check_editor。

[V2 public API contract and operational notes](docs/api-v2.md)
