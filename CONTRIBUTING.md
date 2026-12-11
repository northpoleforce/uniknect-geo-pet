# 参与贡献

欢迎通过 Issue 或 Pull Request 完善现世拓麻歌子的固件、后端与前端看板。

## 开发约束

1. **MicroPython 固件兼容（`micropython/geo_pet/*.py`）**：
   - 禁止使用 Python 3 f-string（统一使用 `%` 格式化），避免在部分 MicroPython 构建下触发语法异常；
   - 严禁复用 `Pin('D8')` / `PD8`（保留给调试串口 REPL）；
   - 新增模块后需确保总占用适配 STM32F413ZH 227 KB Flash 与 110 KB 级可用堆内存。
2. **后端零依赖与安全基线（`server/*.py`）**：
   - 后端仅使用 Python 3.8+ 标准库；
   - 默认绑定 `127.0.0.1`，不开启通配符 CORS，保留安全响应头、Content-Type 校验与请求体大小限制。
3. **前端安全（`web/geo_pet.html`）**：
   - 不使用动态内联 `onclick` 属性拼接，统一使用 `data-*` 事件委托；
   - 动态内容统一经 `escapeHtml()` 转义，链接经 `safeHttpUrl()` 校验。
4. **提交前校验**：
   - 提交 PR 前请确保运行 `python3 tools/verify_geo_pet.py` 全部通过，且不包含任何真实服务器私钥或私有地址。
