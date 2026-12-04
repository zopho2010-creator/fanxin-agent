# 配置

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `FANXIN_ADMIN_PASSWORD` | 管理员密码。设了之后，每次启动若和当前密码不同就会重置为它。不设则第一次启动随机生成并保存到数据目录的 `admin-password.txt`，启动日志里会告诉你位置。 |
| `FANXIN_BASE` | 数据目录的根。默认是仓库根目录（数据在 `data/`，页面来自 `pwa/`）。 |
| `FANXIN_PUBLIC_URL` | 固定对外地址。`install.ps1` 和配对链接会用它；不设则用请求的实际地址。 |
| `FANXIN_PROTECTED_PATHS` | 不允许 Agent 读写的目录列表，默认没有。 |
| `FANXIN_HAPI_CLIENT_DIRECTORY` | Windows 客户端安装包所在的目录。 |
| `FANXIN_TIMEZONE` | 时区。 |

忘记密码时，带着新的 `FANXIN_ADMIN_PASSWORD` 重启就会覆盖旧密码。

## 放在反向代理后面

用下面的方式启动，这样 Gateway 才能拿到真实的地址和协议：

```bash
uvicorn app:app --proxy-headers --forwarded-allow-ips 127.0.0.1
```

Gateway 的登录 Cookie 带 `Secure`，所以除了 localhost，其他地址必须用 HTTPS。具体步骤（Caddy、Tailscale、隧道）见[部署指南](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html)。

## 客户端安装包

要让其他电脑接入，服务器上需要有 Windows 客户端安装包。它比较大，不放在仓库里，在项目的 [Releases 页](https://github.com/zopho2010-creator/fanxin-agent/releases)下载：

- 文件：`Fanxin-HAPI-Windows-0.35.0-fanxin1-open1.zip`，约 176 MB。里面是编译好的 HAPI 客户端和配对脚本，同时附带对应的 AGPL 源码包。
- SHA-256：`66850c21c42617afc05a6faea94109d3abb9adc00082b0a697cc8335004100e4`

服务器按这个固定哈希校验它：

- Windows 服务器：`Install-FanxinServer.ps1 -ClientPackage <zip 路径> -ClientPackageSha256 <上面的哈希>`。
- Linux 服务器：放到 `FANXIN_HAPI_CLIENT_DIRECTORY` 指向的目录。

如果你自己打了包，在同一个目录放一个 `client.json`（`filename`、`bytes`、`sha256`、`version`），服务就会改用它。没有安装包时，服务器和“直接调用 API”的 Bot 照常可用。
