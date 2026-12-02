<p align="center"><img src="logo.png" width="180" alt="astrbot_plugin_human_reply"></p>

# 拟人化发送 astrbot_plugin_human_reply

控制一条回复怎么发出去：发送前清理、分段发送、打字延迟、作息与密度控制、自动补话和表情追加，让机器人的发言节奏更像真人而不是一次性吐完。

**重要：本插件不附带任何角色设定，默认空白。使用前必须手动添加人设——在 AstrBot 人设页配置，或在配置页 autoreply_persona_prompt 中手动填写，否则模型生成类功能没有角色引导。**

## 功能

- 发送前清理：工具代发去重、引用标记解析、上游报错拦截、AI 套话与自我否认清理、来源标注与内部编号清理、插件标记残渣剥离、句末标点删除。
- 分段发送：长回复按句末标点、换行或逗号拆成多条，首段走正常管线，其余段按打字间隔后台补发，带轮次闸门防插队。
- 打字节奏：可按字数模拟真人打字速度，或用固定间隔加随机抖动，支持突发停顿。
- 拟人化节奏：读消息与想一想延迟、时间感知、作息免打扰窗口、发言密度自限、回复长度控制。
- 自动补话：按概率在首条回复后再补一句，支持文案池或模型生成。
- 表情追加：按概率和语气追加表情，支持独立成段。
- 复读提醒：发现自己反复使用同样的开场白时，提示模型换说法。
- 泄露拦截：输出命中系统提示词或角色设定特征串时整条替换。

## 前置关系

| 关系 | 插件 | 说明 |
| --- | --- | --- |
| 软依赖 | chat_context | 本插件借它解析 [引用N] 并插入引用，它借本插件的节奏接口控制接话；缺失时引用不还原，接话节奏接口无人调用 |
| 软依赖 | recall | 分段补发的消息登记给它以便撤回；缺失时补发消息无法统一撤回 |
| 软依赖 | core_auth | 指令标记判断复用其接口；缺失时兜底解析器可能把指令再处理一遍 |

全部缺失时本插件仍可独立工作，仅上述联动失效。

## 安装

1. 将本目录放入 AstrBot 的 data/plugins/ 下。
2. 在管理面板重载插件，配置页会自动生成。
3. 按需打开 segment_reply_enabled、humanize_enabled 等开关。

## 使用教程

1. 发送前清理：各清理项默认多数开启，可在配置页逐项调整。strip_persona_leak_enabled 负责拦截系统提示词泄露，替换文案在 persona_leak_reply 配置。
2. 分段发送：打开 segment_reply_enabled，用 segment_max_parts 控制最多几条，segment_max_chars 控制单段长度。segment_split_chars、segment_split_newline、segment_split_commas 分别控制按标点、换行、逗号拆分。
3. 打字节奏：segment_interval_mode 选 chars 时按 typing_chars_per_second 模拟打字速度，选 random 时用固定间隔加抖动。
4. 拟人化总开关：打开 humanize_enabled 后生效，humanize_read_cps 与 humanize_think_seconds 控制阅读和思考延迟，humanize_only_direct 可限制仅私聊生效。
5. 作息窗口：在 humanize_quiet_windows 配置免打扰时段，窗口内用 humanize_quiet_probability_factor 降低发言概率、humanize_quiet_slow_factor 放慢节奏。
6. 密度与长度：humanize_density_max_per_window 限制时间窗内发言条数，humanize_length_enabled 与 humanize_length_max_chars 控制回复长度。
7. 自动补话：打开 humanize_followup_enabled，用 humanize_followup_probability 控制概率，humanize_followup_pool 配置文案池，humanize_followup_llm 控制是否改用模型生成。
8. 表情：打开 emoji_enabled，emoji_probability 控制追加概率，emoji_tone_mode 决定按关键词还是模型判定语气，emoji_standalone_probability 控制表情独立成段的概率。
9. 引用回复：reply_quote_enabled 需与 chat_context 同时打开，[引用N] 由 chat_context 生产、本插件插入引用段。
10. 首段等待：segment_wait_first_timeout 填 0 时自动按拟人化总上限加 3 秒等待，填正数可手动覆盖，防止补发抢跑导致消息反序。

## 配置说明

| 分组 | 主要配置项 | 含义 |
| --- | --- | --- |
| 引号 | quote_cleanup_enabled / quote_cleanup_allow_pairs / quote_cleanup_keep_apostrophe / quote_cleanup_skip_code / quote_style_note_enabled | 发送前引号规范化与软约束 |
| 句末标点 | strip_end_punctuation_enabled / strip_end_punctuation_chars / strip_end_keep_chars / strip_end_clause_joiner | 删除句末标点 |
| 分段 | segment_reply_enabled / segment_max_parts / segment_max_chars / segment_min_chars / segment_split_chars / segment_split_newline / segment_split_commas | 拆分规则与条数限制 |
| 节奏 | segment_interval_mode / typing_chars_per_second / typing_base_seconds / typing_jitter_ratio / typing_min_seconds / typing_max_seconds | 打字间隔模拟 |
| 突发停顿 | segment_burst_enabled / segment_burst_probability / segment_burst_gap_seconds / segment_pause_probability / segment_pause_seconds | 发送中的停顿模拟 |
| 拟人化 | humanize_enabled / humanize_read_cps / humanize_think_seconds / humanize_min_seconds / humanize_max_seconds / humanize_only_direct | 阅读思考延迟 |
| 时间作息 | humanize_time_awareness_enabled / humanize_timezone_offset_hours / humanize_quiet_windows / humanize_quiet_probability_factor / humanize_quiet_slow_factor | 时间感知与免打扰 |
| 长度密度 | humanize_length_enabled / humanize_length_max_chars / humanize_length_apply_to_main / humanize_density_window_seconds / humanize_density_max_per_window | 长度与发言频率 |
| 自动补话 | humanize_followup_enabled / humanize_followup_probability / humanize_followup_delay_min / humanize_followup_delay_max / humanize_followup_pool / humanize_followup_llm | 补发一句 |
| 表情 | emoji_enabled / emoji_probability / emoji_max_per_message / emoji_mode / emoji_tone_mode / emoji_standalone_probability / emoji_recent_memory | 表情追加 |
| 清理 | strip_ai_cliches_enabled / strip_self_denial_enabled / strip_limitation_excuse_enabled / strip_sources_enabled / strip_plugin_markers_enabled / strip_meta_leak_enabled / strip_internal_ids_enabled | 各类发送前清洗 |
| 泄露拦截 | strip_persona_leak_enabled / persona_leak_reply | 系统提示词泄露兜底 |
| 报错 | hide_upstream_errors / upstream_error_reply | 上游异常文案 |
| 去重 | tool_dup_guard_enabled / outbound_dup_guard_enabled / outbound_dup_guard_seconds | 重复发送防护 |
| 复读提醒 | repeat_guard_enabled / repeat_recent_max / repeat_min_exact | 开场白重复检测 |
| 引用 | reply_quote_enabled / wake_context_mark_temp | 与 chat_context 协作 |
| 首段等待 | segment_wait_first_sent / segment_wait_first_timeout | 补发闸门 |

## 注意事项

- 拟人化与分段功能默认关闭，需要手动打开对应总开关。
- 指令复述 say 与复读机 echo 走原样直发，不经过本插件的发送钩子，不受清理规则影响。
- 引用还原依赖 chat_context，撤回登记依赖 recall，只装本插件时这两项不生效。
- 本插件不内置任何固定管理员账号，权限以 AstrBot 管理面板配置为准。
