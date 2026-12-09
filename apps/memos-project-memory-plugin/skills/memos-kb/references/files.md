# 文件输入、浏览、状态与删除

## 添加文件

```sh
memos kb add-file --kb-id '<真实 KB ID>' --files '["https://example.com/api.pdf"]' --format json
memos kb add-file --kb-id '<真实 KB ID>' --files '[{"content":"https://example.com/api.pdf"}]' --format json
```

`--files` 必须是非空 JSON 数组。现有 CLI 接受字符串元素，或含 `content` 的对象；字符串会转换为 `{"content": "原字符串"}`。可以一次提交多个条目，不把数组写成逗号分隔的普通字符串。

旧云 Skill 也给出 `[{"content":"文档原文"}]` 示例；后端注释将 content 描述为 URL 或 Base64。CLI 会透传 content，不能据此证明云端接受所有原始文本或编码形式。融合启用前需确认原始文本、Base64、文件格式、大小限制与 URL 可访问条件；未确认时说明支持范围，不把服务报错改写为上传成功。

现有参数没有本地路径读取、`--input`、stdin 或 multipart 上传入口。不要把 `/path/to/file.pdf` 当作已读取的文件内容，也不自行将私有文件发布到公网获取 URL。用户仅给本地文件时，说明当前输入限制；只有版本已支持并确认编码契约后，才按授权读取并构造上传内容。

目标 KB 缺失时先询问 ID，或使用用户明确指代的创建回执。材料缺失时询问要加入的内容／URL；二者都缺少可一次问齐。已有一项只问另一项。用户明确要求“新建库并添加这些资料”时，先创建成功拿到 ID，再执行添加；创建失败则不继续。

逐项保留返回的真实文件 ID。受理成功只说明提交被接受；不能宣布全部文件已解析或可检索。部分条目失败时分别报告，不重新提交整个批次。

## 查询详情与处理状态

```sh
memos kb get-file --file-ids '["file-A","file-B"]' --format json
```

此命令只要求 `--file-ids`，不增加 `--kb-id`。ID 必须为非空字符串数组，来自用户或 add-file/list-file 的实际回执；不要把 KB ID、Memory ID 或 taskId 填进去。

读取各文件实际返回的详情和状态，不假定固定嵌套路径。区分受理／排队／处理、成功、失败、未知；具体枚举以服务回执为准。缺少某个文件的返回项时，该文件状态未知，不默认全部成功。

用户只要求查看进度时报告当前状态即可。需要等到处理完成时按服务提示合理间隔查询同一批 ID；终态停止，失败说明原因，查询持续无进展时报告仍在处理，不无限轮询，也不通过重新 add-file 催处理。文件进度使用 get-file，不调用 `memos status`。

## 分页浏览与目标选择

```sh
memos kb list-file --kb-id '<真实 KB ID>' --format json
memos kb list-file --kb-id '<真实 KB ID>' --type document --page 2 --page-size 20 --format json
memos kb list-file --kb-id '<真实 KB ID>' --type skill --format json
```

`--type` 仅支持 `document`、`skill`，省略时不限定类型。默认 `page=1`、`page-size=20`。传正整数；现有 CLI 未声明最大 page-size，不编造服务上限。

根据真实 total、页信息或明确的结束条件翻页。需要全部时覆盖授权范围；只有首页或中途失败时说明已覆盖范围，不能声称已列完。空结果、过滤无匹配与查询失败分别解释。

为查看详情或删除确定文件时，展示编号、名称和完整文件 ID，记录编号映射及目标 KB。用户指定名称唯一精确匹配时可使用该 ID；重名或只有模糊指代时询问选择，不选最相近项。未读取其他页不能断言全库没有该文件。

## 删除指定文件

```sh
memos kb delete-file --kb-id '<真实 KB ID>' --file-ids '["file-A","file-B"]' --format json
```

两个参数均必选。用户已明确目标 ID 与删除意图时直接执行；已知 KB 但不知道文件 ID 时先 list-file，再按用户名称或选择解析 ID。不把“看看有哪些文件”当作删除授权，不把“删这份文档”扩展为 remove 整库。

跨轮编号按此前展示的 ID 解析；必要时重新 list-file 核对原 KB 和目标状态。目标已不存在时说明当前状态，不改删其他文件。回复“全部”只作用于此前明确展示或授权的范围；若请求本身是全库文件，先完成分页确定集合，不能仅删除首页后声称全部完成。没有 `delete-file --all`，最终传入明确 ID 数组。

去重文件 ID，校验选择不存在歧义后提交。CLI／服务负责归属与权限校验；查询失败不能当成目标已删除。批次结果按实际回执分别报告；若只返回整体结果，不编造逐项成功。超时或响应丢失时说明结果未知，先核对可用状态，不自动重发删除或添加请求。
