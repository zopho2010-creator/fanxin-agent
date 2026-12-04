# 开发

## 目录结构

```
gateway/      Python 服务（FastAPI）：登录、Bot、对话、记忆、HAPI 接入，以及后端测试
pwa/          网页界面（共享 UI、Bot 页、管理页）和前端测试
deploy/
  server/     Windows 服务器安装脚本
  hapi/       HAPI Hub 补丁、客户端脚本和安装脚本
docs/
  intro/      功能介绍页（index.html）和部署指南（setup.html）
  images/     文档里的截图
```

## 运行测试

```bash
# 后端（用临时数据目录，别用真实数据）
cd gateway && FANXIN_BASE="$(mktemp -d)" python -m unittest discover -p 'test_*.py'
# 前端
for f in pwa/test_*.cjs deploy/hapi/test_*.cjs; do node "$f" || break; done
```

改了共享界面外壳（`pwa/ui/`）或页面后，运行 `node pwa/build-ui.cjs` 重新生成带内容哈希的资源，再跑前端测试。

## 更多文档

- [功能详解](features.md)
- [配置](configuration.md)
- [Bot 设计与接口](bot-design.md)、[运行时架构](runtime-architecture.md)
- [新用户上手流程设计](onboarding.md)
- [共享界面说明](../DESIGN.md)
- [第三方许可](../THIRD_PARTY_NOTICES.md)
