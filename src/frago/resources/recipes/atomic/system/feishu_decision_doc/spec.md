# feishu_decision_doc 规格说明

## 定位

随 `frago` 包内置的官方原子配方（`Official` 层），为飞书 1v1 私聊与群聊提供「多事务信息同步与决策确认」三栏自动流转云文档（`一、待你拍板 / 二、进行中 / 三、已完成`）。

## 核心契约

1. **零先验与单真源密钥**：凭证仅经 `FRAGO_SECRETS` 注入，由 `feishu_console` 以 `$ref` 指向同槽位 `feishu_send_message`，绝不硬编码私有路径或跨槽位串号。
2. **持久化隔离**：全部账本与基线快照通过 `self.store` 写入 `<用户根>/recipe-data/feishu_decision_doc/`，多并发更新由跨平台 `self.lock(...)` 串行化。
3. **三栏倒金字塔与四模态回读**：支持原生表（≤9 行自动拆表、零空行）、原生勾选框、Callout 计数、Mermaid-to-PNG 自动插图、超长详述子文档外挂；支持 >500 块全量分页回读复选框、底色高亮批注、新增/手改文本与主/子文档评论。
4. **安全护栏**：
   - 建档前只读权限探针，L3 缺权绝不留下空白垃圾文档；
   - 1v1 私聊恒授本人编辑勾选权；群聊默认全群可编辑（支持 `--editors` 收窄），且群聊不可逆高危项恒标 `requires_strong_auth=true`（绝不凭文档勾选签发 `HumanDecisionReceipt`）；
   - 建档后严禁清空重写，跨栏搬移走 `document_revision_id` 乐观锁「深拷贝 → 回读验真 → 删旧」，遇图片/表格等复合块安全降级为原地更新回执。
