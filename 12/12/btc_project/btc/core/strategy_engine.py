"""
LLM决策模块 - 通过 OpenRouter 调用 Claude API 进行策略分析
使用 prompts/system_prompt.py 作为 System Prompt
"""
import json
import time
import requests
from utils.logger import get_logger
from utils.config import AppConfig
from prompts.system_prompt import SYSTEM_PROMPT

logger = get_logger("btc_trader.strategy")


class StrategyEngine:
    """
    通过 OpenRouter 调用 Claude 获取交易决策。
    每次调用都使用完整的策略Skill作为System Prompt。
    """

    def __init__(self, config: AppConfig):
        self.config = config
        self.llm = config.llm
        self.api_url = f"{self.llm.base_url}/chat/completions"
        self.headers = {
            "Authorization": f"Bearer {self.llm.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/btc-auto-trader",
            "X-Title": "BTC Auto Trader",
        }

    def analyze(self, state: dict, max_retries: int = None) -> dict:
        """
        调用 Claude（经 OpenRouter）进行策略分析

        Args:
            state: StateBuilder组装的完整状态JSON
            max_retries: 最大重试次数（默认取配置值）

        Returns:
            解析后的决策dict（包含analysis和actions）
        """
        if max_retries is None:
            max_retries = self.llm.max_retries

        user_message = json.dumps(state, ensure_ascii=False)
        raw_text = ""

        for attempt in range(max_retries):
            try:
                logger.info(
                    f"调用 LLM API [attempt={attempt+1}] "
                    f"model={self.llm.model}, "
                    f"trigger={state.get('trigger')}, "
                    f"price={state.get('current_price')}"
                )

                start_time = time.time()

                payload = {
                    "model": self.llm.model,
                    "max_tokens": self.llm.max_tokens,
                    "temperature": self.llm.temperature,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_message},
                    ],
                }

                # DeepSeek V4 思考模式（Thinking Mode）
                # 注意：思考模式下 temperature/top_p 等采样参数会被API忽略，但不会报错
                if getattr(self.llm, "enable_thinking", False):
                    payload["reasoning_effort"] = self.llm.reasoning_effort  # "high" 或 "max"
                    payload["thinking"] = {"type": "enabled"}

                resp = requests.post(
                    self.api_url,
                    headers=self.headers,
                    json=payload,
                    timeout=self.llm.timeout,
                )

                elapsed = time.time() - start_time
                logger.info(f"LLM 响应耗时: {elapsed:.2f}s, status={resp.status_code}")

                if resp.status_code != 200:
                    error_body = resp.text[:500]
                    logger.error(f"LLM API HTTP {resp.status_code}: {error_body}")
                    # 429/5xx 可重试
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2 ** attempt)
                        continue
                    raise RuntimeError(f"LLM API 错误 {resp.status_code}: {error_body}")

                data = resp.json()

                # OpenRouter 兼容 OpenAI 格式
                choices = data.get("choices", [])
                if not choices:
                    raise ValueError(f"LLM 返回空 choices: {data}")

                message = choices[0].get("message", {})
                raw_text = message.get("content", "").strip()

                # 思考模式下会额外返回 reasoning_content（思考过程），记录到日志便于排查
                reasoning_content = message.get("reasoning_content", "")
                if reasoning_content:
                    logger.info(f"LLM 思考过程（前1000字符）: {reasoning_content[:1000]}")

                if not raw_text:
                    raise ValueError("LLM 返回空内容")

                # 解析JSON
                decision = self._parse_response(raw_text)

                # 校验决策格式
                validation_ok, errors = self._validate_decision(decision, state)
                if not validation_ok:
                    logger.warning(f"决策格式校验问题: {errors}")
                    fatal = [e for e in errors if "FATAL" in e]
                    if fatal:
                        # 记录LLM返回的实际结构，方便调试
                        actual_keys = list(decision.keys()) if isinstance(decision, dict) else type(decision).__name__
                        logger.error(f"LLM返回的JSON顶层键: {actual_keys}")
                        logger.error(f"LLM原始响应前800字符: {raw_text[:800]}")
                        raise ValueError(f"致命校验错误: {fatal}")

                # ---- 详细记录LLM决策 ----
                self._log_decision(decision)

                return decision

            except json.JSONDecodeError as e:
                logger.warning(f"LLM 返回非JSON [attempt={attempt+1}]: {e}")
                logger.error(f"原始响应前500字符: {raw_text[:500]}")
            except requests.Timeout:
                logger.error(f"LLM API 超时 [attempt={attempt+1}]")
                time.sleep(5)
            except requests.ConnectionError as e:
                logger.error(f"LLM API 连接失败 [attempt={attempt+1}]: {e}")
                time.sleep(2 ** attempt)
            except Exception as e:
                logger.error(f"策略分析异常 [attempt={attempt+1}]: {e}")
                time.sleep(2)

        # 所有重试失败
        logger.critical("LLM API 连续失败，返回安全默认决策")
        return self._safe_default_decision("LLM API 连续失败")

    def _log_decision(self, decision: dict):
        """详细记录LLM的完整策略决策"""
        a = decision.get("analysis", {})
        actions = decision.get("actions", [])
        warnings = decision.get("risk_warnings", [])

        # ---- 分析摘要 ----
        stars = "⭐" * a.get("confidence", 0)
        logger.info("─" * 55)
        logger.info(f"📊 LLM 策略决策")
        logger.info(f"  方向: {a.get('direction', '?')}  |  "
                     f"信心: {a.get('confidence', '?')} {stars}  |  "
                     f"行情类型: {a.get('market_type', '?')}")
        logger.info(f"  共振: {'✅ ' + a.get('resonance_direction', '') if a.get('resonance') else '❌ 无共振'}")

        # ---- v3新增状态标记 ----
        flags = []
        if a.get("acceleration_detected"):
            flags.append("🚀加速")
        if a.get("pressure_support_entry"):
            flags.append("📍受压/受撑入场")
        if a.get("trend_inertia"):
            flags.append("⏳惯性")
        if a.get("deviation_too_large"):
            flags.append("📏乖离过大")
        if a.get("macd_divergence"):
            flags.append("↗↘背离")
        if a.get("indicator_resonance"):
            flags.append("🔗指标共振")
        if not a.get("signal_validated"):
            flags.append("❓未验证")
        # v4新增
        macd_za = a.get("macd_zero_axis", "")
        if macd_za:
            flags.append(f"MACD零轴:{macd_za}")
        rsi_ctx = a.get("rsi_context", "")
        if rsi_ctx and rsi_ctx != "neutral":
            flags.append(f"RSI:{rsi_ctx}")
        candle_p = a.get("candle_pattern", "")
        if candle_p and "无" not in candle_p and "normal" not in candle_p:
            flags.append(f"K线:{candle_p}")
        if flags:
            logger.info(f"  标记: {' | '.join(flags)}")

        # ---- 各周期状态 ----
        logger.info(f"  4H: {a.get('4h_status', '-')}")
        logger.info(f"  1H: {a.get('1h_status', '-')}")
        logger.info(f" 15M: {a.get('15m_status', '-')}")

        # ---- 关键价位 ----
        kl = a.get("key_levels", {})
        if kl:
            r1 = kl.get("resistance_1", "-")
            r2 = kl.get("resistance_2", "-")
            s1 = kl.get("support_1", "-")
            s2 = kl.get("support_2", "-")
            logger.info(f"  压力位: {r1} / {r2}  |  支撑位: {s1} / {s2}")

        # ---- 核心逻辑 ----
        reasoning = a.get("reasoning", "")
        if reasoning:
            logger.info(f"  逻辑: {reasoning}")

        # ---- 具体操作 ----
        if actions:
            logger.info(f"  操作 ({len(actions)} 条):")
            for i, act in enumerate(actions, 1):
                act_type = act.get("action", "?")
                parts = [f"    [{i}] {act_type}"]
                if act.get("side"):
                    parts.append(f"side={act['side']}")
                if act.get("price"):
                    parts.append(f"price={act['price']}")
                if act.get("quantity_pct"):
                    parts.append(f"qty={act['quantity_pct']*100:.0f}%")
                if act.get("stop_loss_price"):
                    parts.append(f"SL={act['stop_loss_price']}")
                if act.get("take_profit_price"):
                    parts.append(f"TP={act['take_profit_price']}")
                if act.get("take_profit_2_price"):
                    parts.append(f"TP2={act['take_profit_2_price']}")
                if act.get("new_stop_price"):
                    parts.append(f"newSL={act['new_stop_price']}")
                if act.get("cancel_order_id"):
                    parts.append(f"cancelId={act['cancel_order_id']}")
                logger.info("  ".join(parts))
                if act.get("reason"):
                    logger.info(f"        原因: {act['reason']}")

        # ---- 风险提示 ----
        if warnings:
            for w in warnings:
                logger.warning(f"  ⚠️ {w}")

        # ---- 监控频率建议 ----
        na = decision.get("next_analysis", {})
        if na:
            m1h = na.get("monitor_1h")
            m15m = na.get("monitor_15m")
            parts = []
            if m1h is not None:
                parts.append(f"1H={'🟢开' if m1h else '🔴关'}")
            if m15m is not None:
                parts.append(f"15M={'🟢开' if m15m else '🔴关'}")
            if parts:
                reason = na.get("reason", "")
                logger.info(f"  📡 下周期监控: {' '.join(parts)}  {reason}")

        logger.info("─" * 55)

    def _parse_response(self, raw_text: str) -> dict:
        """解析LLM返回的JSON，增强容错"""
        text = raw_text.strip()

        # 去除可能的markdown代码块包裹
        if text.startswith("```"):
            lines = text.split("\n")
            lines = [l for l in lines if not l.strip().startswith("```")]
            text = "\n".join(lines).strip()

        # 尝试直接解析
        try:
            result = json.loads(text)
            if isinstance(result, dict):
                if "analysis" in result:
                    return result
                # LLM可能用了嵌套包裹（如 {"response": {"analysis": ...}}）
                for key, val in result.items():
                    if isinstance(val, dict) and "analysis" in val:
                        logger.warning(f"JSON被嵌套在'{key}'中，已自动展开")
                        return val
        except json.JSONDecodeError:
            pass

        # 回退：从文本中提取JSON对象（LLM可能在JSON前后添加了文本或thinking块）
        # 策略：找所有顶层{}块，优先返回含"analysis"的那个
        candidates = []
        i = 0
        while i < len(text):
            if text[i] == "{":
                depth = 0
                start_pos = i
                for j in range(i, len(text)):
                    if text[j] == "{":
                        depth += 1
                    elif text[j] == "}":
                        depth -= 1
                        if depth == 0:
                            candidates.append(text[start_pos:j+1])
                            i = j + 1
                            break
                else:
                    break  # 未闭合，跳出
            else:
                i += 1

        for json_str in candidates:
            try:
                result = json.loads(json_str)
                if isinstance(result, dict) and "analysis" in result:
                    logger.warning("从LLM响应中提取到含analysis的JSON块")
                    return result
            except json.JSONDecodeError:
                continue

        # 没有含analysis的，尝试返回第一个有效的JSON dict
        for json_str in candidates:
            try:
                result = json.loads(json_str)
                if isinstance(result, dict):
                    logger.warning(f"未找到含analysis的JSON，使用第一个有效JSON（keys={list(result.keys())[:5]}）")
                    return result
            except json.JSONDecodeError:
                continue

        # 所有尝试失败，记录原文并抛出异常
        logger.error(f"无法解析LLM响应为JSON，原文前500字符: {raw_text[:500]}")
        raise json.JSONDecodeError("无法从LLM响应中提取有效JSON", raw_text, 0)

    def _validate_decision(self, decision: dict, state: dict) -> tuple[bool, list[str]]:
        """校验LLM返回的决策是否合理"""
        errors = []

        # 1. 必要字段
        if "analysis" not in decision:
            errors.append("FATAL: 缺少analysis字段")
            return False, errors
        if "actions" not in decision:
            errors.append("FATAL: 缺少actions字段")
            return False, errors

        analysis = decision["analysis"]
        actions = decision["actions"]

        # 1.5 强制使用权威行情类型（程序确定性计算+双轮迟滞确认）
        # 实测LLM在相同EMA状态下会对trending/ranging边界反复改判，
        # 此处无条件以程序判定为准，LLM的market_type仅作对照记录
        mt_info = state.get("market_type_info", {})
        if mt_info.get("confirmed"):
            llm_mt = analysis.get("market_type", "")
            auth_mt = mt_info["confirmed"]
            if llm_mt != auth_mt:
                errors.append(
                    f"market_type被覆盖: LLM判定'{llm_mt}' → 程序权威值'{auth_mt}'"
                )
                analysis["market_type_llm_raw"] = llm_mt  # 保留LLM原判定供复盘
                analysis["market_type"] = auth_mt
            # market_type_changed 同样以程序迟滞判定为准
            auth_changed = bool(mt_info.get("changed", False))
            if bool(analysis.get("market_type_changed", False)) != auth_changed:
                analysis["market_type_changed"] = auth_changed

        # 1.6 底仓保护：core_trailing阶段禁止重建固定止盈 + 禁止部分减仓
        # TP1+TP2成交后剩余的~30%底仓，其退出方式只能是：
        # 移动止损追踪(move_stop_loss) / 均线反向交叉整体平仓 /
        # RSI老二老三平仓 / 主动止盈(close_long/close_short)。
        # 实盘教训(2026-07-10日志)：仅封place/move_take_profit时，LLM会改用
        # "背离→减仓40-50%"对底仓连续切割(0.005→0.003→0.001)，底仓照样消失。
        # 背离锁利的目的在TP1/TP2成交时已经完成，底仓阶段对背离的正确响应
        # 是收紧追踪止损，而不是再减仓。
        pos_stage = state.get("position_summary", {}).get("position_stage", "")
        if pos_stage == "core_trailing":
            CORE_BLOCKED = ("place_take_profit", "move_take_profit", "reduce_position")
            blocked = [a for a in actions if a.get("action") in CORE_BLOCKED]
            if blocked:
                for a in blocked:
                    errors.append(
                        f"底仓阶段(core_trailing)禁止{a.get('action')}，已剥离"
                        f"（底仓只能移动止损追踪或整体平仓，部分减仓/固定止盈都会瓦解底仓）"
                    )
                actions = [a for a in actions if a.get("action") not in CORE_BLOCKED]
                decision["actions"] = actions
                if not actions:
                    actions.append({"action": "hold",
                                    "reason": "底仓阶段，固定止盈/部分减仓已被系统剥离，改为持有+追踪止损"})

        # 1.7 背离减仓防重复：上一轮已执行过减仓且本轮背离标记仍在
        # → 不允许对同一背离信号再次减仓（初始/部分止盈阶段适用）
        last_ctx = state.get("last_decision_context", {}) or {}
        last_executed = last_ctx.get("last_executed_actions", []) or []
        if ("reduce_position" in last_executed
                and analysis.get("macd_divergence")
                and any(a.get("action") == "reduce_position" for a in actions)):
            errors.append(
                "上一轮已执行背离减仓，同一背离信号不重复减仓，reduce_position已剥离"
                "（背离减仓每个背离事件只执行一次）"
            )
            actions = [a for a in actions if a.get("action") != "reduce_position"]
            decision["actions"] = actions
            if not actions:
                actions.append({"action": "hold",
                                "reason": "背离减仓已在上一轮完成，本轮持有观察"})

        # 2. confidence范围
        confidence = analysis.get("confidence", 0)
        if not (0 <= confidence <= 5):
            errors.append(f"confidence超出范围: {confidence}")

        # ---- 2.5 confidence cap 强制体系（多个cap取最低值）----
        caps = []  # 收集所有适用的cap

        # 规则A: 趋势惯性阶段 → cap=2
        if analysis.get("trend_inertia"):
            caps.append((2, "趋势惯性阶段"))

        # 规则B: 未经回踩验证的信号 → cap=3
        if analysis.get("signal_validated") is False:
            caps.append((3, "信号未经回踩验证"))

        # 规则C: 高一级周期死叉期间，前1-2个金叉 → cap=3
        # cross_count_same_dir 由 StateBuilder 跨周期计算得出
        market_data = state.get("market_data", {})
        for tf in ["15m", "1h"]:
            tf_data = market_data.get(tf, {})
            cross_info = tf_data.get("cross_info", {})
            cross_type = cross_info.get("cross_type", "")
            cross_count = cross_info.get("cross_count_same_dir", 99)
            higher_type = cross_info.get("higher_tf_cross_type", "")
            # 只有在高一级死叉期间的金叉才触发cap（反之亦然）
            is_counter_trend = (
                (cross_type == "golden_cross" and "death" in higher_type) or
                (cross_type == "death_cross" and "golden" in higher_type)
            )
            if is_counter_trend and cross_count <= 2:
                higher_tf = {"15m": "1h", "1h": "4h"}.get(tf, "?")
                caps.append((3, f"{higher_tf}死叉期间{tf}第{cross_count}个反向交叉"))
                break  # 只需要检测到一个就够了

        # 规则D: 日线与4H方向冲突 → confidence降1级
        d1_data = market_data.get("1d", {})
        h4_data = market_data.get("4h", {})
        d1_ema_rel = d1_data.get("ema_relationship", "")
        h4_ema_rel = h4_data.get("ema_relationship", "")
        d1_h4_conflict = False
        if d1_ema_rel and h4_ema_rel:
            d1_bull = "golden" in d1_ema_rel or "bullish" in d1_ema_rel
            d1_bear = "death" in d1_ema_rel or "bearish" in d1_ema_rel
            h4_bull = "golden" in h4_ema_rel or "bullish" in h4_ema_rel
            h4_bear = "death" in h4_ema_rel or "bearish" in h4_ema_rel
            if (d1_bull and h4_bear) or (d1_bear and h4_bull):
                d1_h4_conflict = True

        # 应用所有cap（取最低值）
        if caps:
            min_cap, min_reason = min(caps, key=lambda x: x[0])
            all_reasons = ", ".join(f"{r}(cap={c})" for c, r in caps)
            if confidence > min_cap:
                errors.append(
                    f"confidence {confidence}→{min_cap}，"
                    f"适用规则: {all_reasons}"
                )
                analysis["confidence"] = min_cap
                confidence = min_cap

        # 日线4H冲突单独处理（降1级而非cap）
        if d1_h4_conflict and confidence > 1:
            new_conf = confidence - 1
            errors.append(
                f"日线与4H方向冲突，confidence {confidence}→{new_conf}"
            )
            analysis["confidence"] = new_conf
            confidence = new_conf

        # ---- 2.55 confidence与开仓量绑定 ----
        # 此前的问题：confidence被cap降级后（如4→3），LLM按confidence=4
        # 生成的开仓量（如二买15-20%）不会同步缩减，导致降级形同虚设。
        # 仓位上限表与提示词的一买/二买/三买框架一致：
        #   conf ≤1 → 禁止开仓（后续第3步过滤）
        #   conf 2-3 → 排头兵/侦察兵 ≤10%
        #   conf 4   → 二买级 ≤20%
        #   conf 5   → 三买级 ≤30%
        CONF_QTY_CAP = {0: 0.0, 1: 0.0, 2: 0.10, 3: 0.10, 4: 0.20, 5: 0.30}
        qty_cap = CONF_QTY_CAP.get(confidence, 0.10)
        OPEN_ACTIONS = ("open_long", "open_short", "add_position", "place_limit_entry")
        for action in actions:
            if action.get("action") in OPEN_ACTIONS:
                q = action.get("quantity_pct")
                if q is not None and q > 1.0:
                    q = q / 100.0  # 提前规范化，避免与cap比较失真（第5步还会再查）
                    action["quantity_pct"] = q
                if q is not None and q > qty_cap:
                    errors.append(
                        f"{action['action']} quantity_pct {q:.2f} 超过 "
                        f"confidence={confidence} 允许上限 {qty_cap:.2f}，已缩减"
                    )
                    action["quantity_pct"] = qty_cap

        # 2.6 v4: 加仓时检查持仓是否有利润
        pos_summary = state.get("position_summary", {})
        if pos_summary.get("has_position") and not pos_summary.get("position_profitable", True):
            adding_actions = [
                a for a in actions
                if a.get("action") == "add_position"
            ]
            if adding_actions:
                errors.append("持仓亏损时不允许加仓(用盈利加仓原则)，add_position被过滤")
                decision["actions"] = [
                    a for a in actions if a.get("action") != "add_position"
                ]
                actions = decision["actions"]

        # 3. confidence=1时不允许开仓
        if confidence <= 1:
            opening_actions = [
                a for a in actions
                if a.get("action") in ("open_long", "open_short", "add_position", "place_limit_entry")
            ]
            if opening_actions:
                errors.append(f"confidence={confidence}但有开仓action，将被过滤")
                decision["actions"] = [
                    a for a in actions
                    if a.get("action") not in ("open_long", "open_short", "add_position", "place_limit_entry")
                ]

        # 4. 开仓必须有止损和止盈
        for action in actions:
            act_type = action.get("action", "")
            if act_type in ("open_long", "open_short", "add_position", "place_limit_entry"):
                if not action.get("stop_loss_price"):
                    errors.append(f"FATAL: {act_type} 缺少 stop_loss_price")
                if not action.get("take_profit_price"):
                    errors.append(f"FATAL: {act_type} 缺少 take_profit_price")

                # 止损方向校验
                price = action.get("price") or state.get("current_price", 0)
                sl = action.get("stop_loss_price", 0)
                tp = action.get("take_profit_price", 0)

                if act_type in ("open_long", "add_position", "place_limit_entry") and action.get("side", "") != "sell":
                    if sl and price and sl >= price:
                        errors.append(f"做多止损({sl})必须低于入场价({price})")
                    if tp and price and tp <= price:
                        errors.append(f"做多止盈({tp})必须高于入场价({price})")
                elif act_type in ("open_short",) or action.get("side") == "sell":
                    if sl and price and sl <= price:
                        errors.append(f"做空止损({sl})必须高于入场价({price})")
                    if tp and price and tp >= price:
                        errors.append(f"做空止盈({tp})必须低于入场价({price})")

        # 5. quantity_pct 合理性校验（防止LLM输出错误导致意外全仓平仓）
        CLOSE_ACTIONS = ("close_long", "close_short", "reduce_position")
        for action in actions:
            act_type = action.get("action", "")
            qty_pct = action.get("quantity_pct")
            if qty_pct is not None:
                # 检查是否误用整数（如写40而非0.40）
                if qty_pct > 1.0:
                    corrected = qty_pct / 100.0
                    errors.append(
                        f"quantity_pct={qty_pct} > 1.0，疑似整数误写，"
                        f"自动修正为 {corrected:.2f}"
                    )
                    action["quantity_pct"] = corrected
                    qty_pct = corrected
                # 平仓/减仓动作：qty_pct 过小（<5%）大概率是LLM输出错误
                if act_type in CLOSE_ACTIONS and qty_pct < 0.05:
                    errors.append(
                        f"FATAL: {act_type} quantity_pct={qty_pct} 过小(<5%)，"
                        f"疑似LLM输出错误（理由: {action.get('reason', '')}），已过滤"
                    )
                    action["_filtered"] = True

        actions = [a for a in actions if not a.get("_filtered")]
        decision["actions"] = actions

        # 6. 止损止盈管理类action必须包含价格字段
        PRICE_FIELD_RULES = {
            "place_stop_loss":   ("price", "stop_loss_price", "new_stop_price"),
            "place_take_profit": ("price", "take_profit_price", "new_tp_price"),
            "move_stop_loss":    ("new_stop_price",),
            "move_take_profit":  ("new_tp_price",),
        }
        filtered_actions = []
        for action in actions:
            act_type = action.get("action", "")
            candidate_fields = PRICE_FIELD_RULES.get(act_type)
            if candidate_fields:
                has_price = any(action.get(f) for f in candidate_fields)
                if not has_price:
                    errors.append(
                        f"FATAL: {act_type} 缺少价格字段 "
                        f"(需要 {' / '.join(candidate_fields)} 之一), 已过滤"
                    )
                    continue  # 跳过该action
            filtered_actions.append(action)
        decision["actions"] = filtered_actions
        actions = filtered_actions

        # 7. 矛盾检测
        action_types = [a["action"] for a in actions]
        if "open_long" in action_types and "open_short" in action_types:
            errors.append("FATAL: 同时开多和开空")

        has_fatal = any("FATAL" in e for e in errors)
        return not has_fatal, errors

    def _safe_default_decision(self, reason: str) -> dict:
        """安全默认决策（不操作）"""
        return {
            "analysis": {
                "4h_status": "无法分析",
                "1h_status": "无法分析",
                "15m_status": "无法分析",
                "resonance": False,
                "resonance_direction": "none",
                "market_type": "transitioning",
                "direction": "neutral",
                "confidence": 0,
                "key_levels": {},
                "reasoning": reason,
            },
            "actions": [{"action": "no_action", "reason": reason}],
            "risk_warnings": [f"系统异常: {reason}"],
        }

    def ping(self) -> bool:
        """测试 OpenRouter API 连通性"""
        try:
            resp = requests.post(
                self.api_url,
                headers=self.headers,
                json={
                    "model": self.llm.model,
                    "max_tokens": 10,
                    "messages": [{"role": "user", "content": "ping"}],
                },
                timeout=15,
            )
            return resp.status_code == 200
        except Exception as e:
            logger.error(f"LLM API ping 失败: {e}")
            return False