# ChatGPT 订阅聊天

Gateway 直接连接 `https://api.openai.com/v1/responses`，无需 Chromium、VNC 或常驻 Codex。
已有 `chatgpt-web:default` 会话 ID 作为兼容别名保留；网页会话地址和历史消息不删除。
服务器一次处理一个订阅请求。普通聊天的历史由 Fanxin 数据库提供。

网页授权已完成，授权页面和接口已移除。现有凭据由服务器继续自动续期。

## 管理员在电脑本地授权（备用）

安装 `requirements-login.txt` 中的依赖，运行：

```powershell
python gateway\chatgpt_plan_login.py --output <本地目录>\chatgpt-plan.credentials
```

凭据目录应只允许管理员和 SYSTEM 访问。登录程序只监听 `127.0.0.1`，使用
PKCE/state/nonce、JWKS 签名和账户验证。请在自己的浏览器中完成 OpenAI 登录
与订阅授权；不要把凭据文件、回调地址或令牌发到聊天中。

授权成功后，把凭据文件传到服务器临时路径，并以 `0600` 权限导入
`<数据目录>/chatgpt-plan.credentials`。导入时将凭据中的
`ext_agent_host_id` 替换为服务器持久保存的
`<数据目录>/chatgpt-plan.host-id`；不要覆盖服务器的主机 ID。
之后由服务器独占令牌续期；不要在本地继续刷新同一份可轮换令牌。

Gateway 从该文件读取授权，不需要重启。前端刷新模型列表即可看到此账户的
可用模型。管理员可在 `/chatgpt-subscription` 查看授权状态。
该最小部署沿用原来的服务器共用账户，使用者会消耗同一份订阅额度。

## 验证

先确认订阅授权范围和账户模型列表，再验证一次真实 Responses 请求收到
`response.completed`。只有完成事件代表成功；HTTP 200、部分文字或模型列表
均不能单独证明模型可用。

此接入不提供网页图像生成能力。图片输入取决于所选模型；前端上传权限和大小
检查仍然生效。遇到授权失效时重新运行本地授权流程。

官方文档：
- https://developers.openai.com/siwc/token-sharing-open-source/sign-in
- https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms
- https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
