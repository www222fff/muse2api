# 部署 Ant Browser（每账号一浏览器 / 一号一 IP 的后端）

`MUSE2API_BROWSER_BACKEND=ant` 使用官方 [black-ant/Ant-Browser](https://github.com/black-ant/Ant-Browser) 的
Launch API。每个账号分别使用独立 profile、数据目录和代理，muse2api 连接对应实例的 DevTools 端口。
生产仅使用获授权的账号进行交互登录，开发验收使用 mock driver 或自有测试身份服务。

## 0. 结论先行

| 项 | 结论 |
| --- | --- |
| 无头运行 | 可行。`Xvfb :98` + `DISPLAY=:98` 即可，不需要 dbus/AT-SPI |
| API 监听 | 监听 `127.0.0.1:19876`，网关还需要访问各实例的独立 DevTools 端口（见 §3） |
| 鉴权 | `config.yaml` 里 `auth.enabled=true` + key，header 名 `X-Ant-Api-Key` |
| 内核 | 必须自备 fingerprint-chromium，放进 `chrome/fpchromium-<ver>/` 后注册为 `core-fpchromium-<ver>` |
| 并发 | 一个 Ant 进程可同时跑多个 profile，各 profile `debugPort` 独立 |
| 失败路径 | 内核缺失/已在运行等错误要等 ~15s 才返回，客户端超时必须 ≥30s |

## 1. 安装（宿主）

```bash
# 资产来自 black-ant/Ant-Browser 官方 Releases（示例版本 v1.9.7）
curl -fL -o /tmp/ant.deb https://github.com/black-ant/Ant-Browser/releases/download/v1.9.7/ant-browser_1.9.7_amd64.deb
sha256sum /tmp/ant.deb          # 对照 GitHub 的 digest

dpkg -x /tmp/ant.deb /opt/ant-browser
# deb 内多一层目录：可执行文件在
ls /opt/ant-browser/opt/ant-browser/ant-chrome
```

依赖（Ubuntu 24.04 的 t64 包名）：

```bash
apt-get install -y libgtk-3-0t64 libasound2t64 libcups2t64 xvfb xauth
```

内核（按需选择版本，示例 150.0.7871.186）：

```bash
mkdir -p /opt/ant-browser/opt/ant-browser/chrome/fpchromium-150
# 解压 fingerprint-chromium 到此目录，确保其中有 chrome/ 与 chrome_sandbox
/opt/ant-browser/opt/ant-browser/chrome/fpchromium-150/chrome --version
```

## 2. 配置与启动

在 Ant 实际加载的 `config.yaml` 中启用鉴权，使用服务账号可读取的权限保存密钥。

```yaml
auth:
  enabled: true
  apiKey: "REPLACE_WITH_LONG_RANDOM_KEY"   # 实测 header: X-Ant-Api-Key
```

为 Ant 准备专用非 root 用户 `ant-browser`，授予它浏览器程序的执行权限和其 profile 数据目录的写权限。以下 systemd 单元由 `xvfb-run` 管理显示服务的生命周期。

```ini
# /etc/systemd/system/ant-browser.service
[Unit]
Description=Ant Browser (headless)
After=network.target

[Service]
Type=simple
User=ant-browser
WorkingDirectory=/opt/ant-browser/opt/ant-browser
ExecStart=/usr/bin/xvfb-run -a --server-args="-screen 0 1920x1080x24 -nolisten tcp" /opt/ant-browser/opt/ant-browser/ant-chrome
Restart=always
RestartSec=5
# 只允许本机访问 19876 由应用自身保证；不要额外加 --inspect 之类端口
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
```

自检：

```bash
curl -s -H 'X-Ant-Api-Key: KEY' http://127.0.0.1:19876/api/health
ss -ltnp | grep 19876      # 应为 127.0.0.1:19876
```

## 3. 配置网关到 Ant 的连接

优先将网关和 Ant 放在同一宿主机及网络命名空间。Linux 容器可以使用宿主网络，采用宿主网络时按宿主监听地址配置反向代理和端口。

```env
MUSE2API_DRIVER=browser
MUSE2API_BROWSER_BACKEND=ant
MUSE2API_ANT_API_URL=http://127.0.0.1:19876
MUSE2API_ANT_API_KEY=REPLACE_WITH_LONG_RANDOM_KEY
MUSE2API_ANT_API_HEADER=X-Ant-Api-Key
MUSE2API_ANT_CORE_ID=core-fpchromium-150
```

网关使用 `MUSE2API_ANT_API_URL` 的主机和 Launch API 返回的 `debugPort` 连接实例。若用独立网络命名空间，部署层需要把 API 和各实例的 DevTools 端口都通过私网转发，并保留 DevTools 端口号。单独转发 Launch API 端口不足以建立 CDP 连接。DevTools 只允许网关访问。

## 4. 与 muse2api 的契约

- 建 profile 的 body 必须嵌套：`{"profile": {...}}`，扁平 body 返回 400 `invalid request body`；
- **代理只认 profile body**：`proxyMode:"local"` + `proxyConfig`（**字符串 URL**，不是对象）写在
  create/update body 里才会落库；写在 `/api/launch` body 里只对当次启动生效，stop 后回到
  profile 里的值。不配代理就**整个省略**这两个字段——`proxyMode:"direct"` 的 PUT 会 500，
  清空代理（传空串）同样 500；
- `proxyConfig` 带 `user:pass@` 时 Ant 自动起 xray 桥接成 `socks5://127.0.0.1:<随机端口>`，
  凭据只进 xray 配置、不出现在浏览器 argv（`--proxy-server` 里看不到），代理侧日志可见
  `CONNECT`。密码按 URL 规则 percent-decode，特殊字符必须先 encode；
- `socks5://` 可用；`socks5h://` 直接 500（`不支持的代理协议: unknown`）。muse2api 的
  `ant_client` 会把 `socks5h://` 降级成 `socks5://`（Chromium 的 SOCKS5 本就在代理侧解析域名）；
- `coreId`：`GET /api/cores` 不存在（会落到 CDP 反代返回 503）。省略时 Ant 自动回填
  `core-fpchromium-150`；填错不会在建 profile 时报错，要到 launch 才 500「内核不存在」；
- `POST /api/launch` 返回 `debugPort`；`cdpUrl` 指向 Ant 的**统一入口**（最近启动的那个
  profile），并发时会串号，所以 muse2api 只用 `debugPort` 拼 per-profile DevTools URL；
- `/api/runtime/active` **只返回最后一个**实例，不是列表；要判断单个账号是否在跑，查
  `/api/profiles/{id}/status`；
- 删除 profile 后 `/api/profiles` 中不再列出该对象，浏览器数据目录需单独核对保留策略；
- 每个账号的 profile 名固定为 `muse2api-<account_id>`，重启后按名复用，不会重复建。

### 错误码速查（1.9.7 实测）

| 场景 | 返回 |
|---|---|
| profile 不存在 | 404 `profile selector matched no instance` |
| 删除不存在的 profile | 404 `profile not found` |
| 已在运行再 launch | 200，同 pid/debugPort |
| 内核 JSON 缺失/无效 | 500（校验类立即返回；浏览器起不来才卡 15s） |
| 代理协议非法（含 `socks5h`） | 500 |
| 未带/错误 api key | 401，body 里带期望的 header 名 |

### 监听地址

`launch_server` 的监听地址在 1.9.7 里是**硬编码 `127.0.0.1`**（`net.Listen("tcp", "127.0.0.1:port")`），
没有 `--listen` 参数也没有配置项。跨容器连接见 §3。

## 5. 上线核对清单

在「代理池」导入代理并完成出口检测。在「账号池」新增待授权账号，绑定代理，再点击「打开登录窗口」。在 Ant Browser 的对应窗口完成登录及二次验证，在「登录任务」查看进度。

`MUSE2API_PROXY_REQUIRE_BINDING=true` 要求启用代理池、禁用直连，并使用隔离浏览器后端。严格模式会暂停出口未知、出口重复或会话与当前代理绑定不符的账号。升级后请逐个检查绑定并重新授权。代理连接参数变化、禁用后恢复以及检测到出口变化时，都需要重新授权。

```bash
# 1) Ant 活着且带鉴权
curl -s -o /dev/null -w '%{http_code}\n' -H "X-Ant-Api-Key: $KEY" http://$RELAY/api/health   # 200
curl -s -o /dev/null -w '%{http_code}\n' http://$RELAY/api/health                              # 401

# 2) 检查网关就绪状态和驱动信息
curl -s http://127.0.0.1:18610/readyz | jq '{ready, driver}'

# 3) 给一个账号发登录任务（管理接口）
curl -s -X POST http://127.0.0.1:18610/admin/accounts/acc_x/login \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"mode":"manual"}' | jq

# 4) 出口 IP 校验：账号绑定的代理 == 登录/请求实际出口
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:18610/admin/proxies | jq '.data[].exit_ip'
```

在隔离验收环境给两个测试 profile 同时建任务，核对各任务绑定的 profile、浏览器实例和出口。代理列表的 `exit_ip` 是代理探测结果，浏览器的实际出口需通过自有测试端点单独验证。检查人工登录是否打开正确 profile，任务等待接管时应提供可读取的截图。确认数据备份、上一版镜像的摘要及恢复步骤后再进入生产验收。

## 6. 回滚

1. 使用切换前记录的镜像摘要、配置副本及数据卷启动上一版网关。
2. 验证 `/healthz`、`/readyz` 和既有 API 契约，确认入口恢复后再停掉候选实例。
3. 保留 Ant profile 数据，并依据数据兼容性验收结果选择原卷或切换前备份。
