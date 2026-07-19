import json
import re
import uuid
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List
from urllib.parse import urlparse


class MemoryManager:
    """长期记忆管理器 - 持久化存储
    ★ v8.0 重构 — 文本 SOP 架构:
      核心收敛为两大支柱: "凭证 (Credential)" 和 "文本操作指南 (SOP)"
      SOP 不再存储可回放的操作序列 (skill_sequence)，
      而是由 LLM 将成功的 DOM 交互轨迹提炼为自然语言操作指南 (guide_text)，
      按网址域名存储，下次访问时作为提示词注入给 LLM 参考。
    """

    def __init__(self, memory_file: str = "./geonavigator_memory.json"):
        self.memory_file = Path(memory_file)
        self.memories: Dict[str, Dict[str, Any]] = {}
        self._cleanup_counter = 0
        self._load()

    def _load(self):
        if self.memory_file.exists():
            try:
                with open(self.memory_file, 'r', encoding='utf-8') as f:
                    self.memories = json.load(f)
            except Exception:
                self.memories = {}

    def _save(self):
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.memory_file, 'w', encoding='utf-8') as f:
            json.dump(self.memories, f, ensure_ascii=False, indent=2)

    def store(self, key: str, value: str, category: str = "other",
              description: str = "") -> Dict[str, Any]:
        entry = {
            "key": key,
            "value": value,
            "category": category,
            "description": description,
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "access_count": 0
        }
        is_update = key in self.memories
        self.memories[key] = entry
        self._save()
        return {
            "success": True,
            "action": "updated" if is_update else "created",
            "key": key,
            "category": category
        }

    def recall(self, key: Optional[str] = None, category: Optional[str] = None,
               keyword: Optional[str] = None) -> Dict[str, Any]:
        results = []
        for k, entry in self.memories.items():
            if key and k != key:
                continue
            if category and category != "all" and entry.get("category") != category:
                continue
            if keyword:
                kw = keyword.lower()
                if (kw not in k.lower() and
                    kw not in entry.get("value", "").lower() and
                    kw not in entry.get("description", "").lower()):
                    continue
            entry["access_count"] = entry.get("access_count", 0) + 1
            entry["last_accessed"] = datetime.now().isoformat()
            results.append(entry)
        self._save()
        return {"success": True, "count": len(results), "memories": results}

    def delete(self, key: str) -> Dict[str, Any]:
        if key in self.memories:
            del self.memories[key]
            self._save()
            return {"success": True, "key": key, "action": "deleted"}
        return {"success": False, "error": f"记忆不存在: {key}"}

    # ==================== ★ 自动凭证管理 ====================

    # ==================== ★★ SOP 匹配 (v8.0 文本SOP) ====================

    @staticmethod
    def _parse_sop_json(raw_value: str) -> Optional[Dict[str, Any]]:
        """尝试从 memory value 中解析出文本 SOP JSON (仅识别 guide_text 格式)"""
        if not raw_value or not raw_value.strip():
            return None
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, dict) and "guide_text" in parsed:
                guide = parsed["guide_text"]
                if isinstance(guide, str) and len(guide) > 0:
                    return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        return None

    @staticmethod
    def _match_url_pattern(url: str, pattern: str) -> int:
        """
        将 URL 与 url_pattern 进行匹配。
        返回匹配分数 (0=不匹配, 分数越高越精确)。

        支持的 pattern 格式:
          - 通配符:  "urs.earthdata.nasa.gov/*" / "*.copernicus.eu/*"
          - 正则:    "regex:https?://urs\\.earthdata\\.nasa\\.gov/.*"
          - 纯域名:  "earthdata.nasa.gov" (自动匹配该域名下所有路径)
        """
        url_lower = url.lower().strip()
        pattern = pattern.strip()

        # 正则模式
        if pattern.startswith("regex:"):
            regex_str = pattern[6:].strip()
            try:
                if re.match(regex_str, url_lower, re.IGNORECASE):
                    return 80
            except re.error:
                pass
            return 0

        pattern_lower = pattern.lower().strip()
        # 去除协议前缀
        for prefix in ("https://", "http://"):
            if url_lower.startswith(prefix):
                url_no_scheme = url_lower[len(prefix):]
                break
        else:
            url_no_scheme = url_lower

        for prefix in ("https://", "http://"):
            if pattern_lower.startswith(prefix):
                pattern_lower = pattern_lower[len(prefix):]
                break

        # 将通配符 pattern 转为正则
        # 先转义除 * 以外的特殊字符
        regex_parts = []
        for part in pattern_lower.split("*"):
            regex_parts.append(re.escape(part))
        regex_str = ".*".join(regex_parts)

        try:
            if re.fullmatch(regex_str, url_no_scheme, re.IGNORECASE):
                # 完整匹配 — 根据 pattern 的具体程度打分
                # 没有通配符 = 100, 有一个 * = 90, 有多个 * = 70
                star_count = pattern_lower.count("*")
                specificity = len(pattern_lower.replace("*", ""))
                if star_count == 0:
                    return 100 + specificity
                elif star_count == 1:
                    return 90 + specificity
                else:
                    return 70 + specificity
        except re.error:
            pass

        # 纯域名兜底: pattern 可能只是 "earthdata.nasa.gov"
        if "*" not in pattern_lower and "/" not in pattern_lower:
            if pattern_lower in url_no_scheme.split("/")[0]:
                return 50

        return 0

    def get_variables_from_credentials(self, url: str) -> Dict[str, str]:
        """
        从凭证记忆中提取变量字典，用于填充文本 SOP 中的占位符。

        Returns:
            {"USERNAME": "user@email.com", "PASSWORD": "xxx", ...}
        """
        variables = {}
        cred_result = self.auto_recall_for_url(url)
        if not cred_result.get("found"):
            return variables

        for cred in cred_result.get("credentials", []):
            raw = cred.get("value", "")
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for k, v in parsed.items():
                        key_upper = k.upper().strip()
                        # 映射常见字段名到标准占位符
                        if any(w in key_upper for w in ("USER", "LOGIN", "EMAIL", "ACCOUNT")):
                            variables["USERNAME"] = str(v)
                        elif any(w in key_upper for w in ("PASS", "PWD")):
                            variables["PASSWORD"] = str(v)
                        elif any(w in key_upper for w in ("API", "KEY", "TOKEN", "SECRET")):
                            variables["API_KEY"] = str(v)
                        else:
                            variables[key_upper] = str(v)
            except (json.JSONDecodeError, TypeError):
                continue

        return variables

    @staticmethod
    def extract_site_key(url: str) -> str:
        try:
            parsed = urlparse(url)
            host = parsed.hostname or ""
            if host.startswith("www."):
                host = host[4:]
            return host.lower()
        except Exception:
            return ""

    def auto_recall_for_url(self, url: str) -> Dict[str, Any]:
        """★ v4.3 改进: 精确匹配优先，模糊匹配加权，减少误匹配"""
        site_key = self.extract_site_key(url)
        if not site_key:
            return {"found": False, "credentials": [], "message": "无法从URL提取站点信息"}

        domain_parts = site_key.replace('.', ' ').split()
        # ★ 修复: 保留 'data' 在 skip 列表中，改用 "至少2个关键词匹配" 策略降低误匹配
        skip_words = {'com', 'org', 'net', 'cn', 'edu', 'gov', 'ac', 'co',
                       'www', 'ftp', 'http', 'https'}
        keywords = [p for p in domain_parts if p not in skip_words and len(p) > 2]

        found_credentials = []
        for key, entry in self.memories.items():
            if entry.get("category") != "credential":
                continue

            key_lower = key.lower()
            value_lower = entry.get("value", "").lower()
            desc_lower = entry.get("description", "").lower()
            combined = key_lower + " " + value_lower + " " + desc_lower

            # 策略1: 完整域名匹配 (最精确)
            if site_key in combined:
                entry["access_count"] = entry.get("access_count", 0) + 1
                entry["last_accessed"] = datetime.now().isoformat()
                found_credentials.append({
                    "key": key, "value": entry["value"],
                    "description": entry.get("description", ""),
                    "match_type": "exact_domain"
                })
                continue

            # 策略2: 关键词匹配 — 需要至少2个关键词命中 (或唯一关键词长度>=5)
            matched_kws = [kw for kw in keywords if kw in combined]
            if len(matched_kws) >= 2 or (len(matched_kws) == 1 and len(matched_kws[0]) >= 5):
                entry["access_count"] = entry.get("access_count", 0) + 1
                entry["last_accessed"] = datetime.now().isoformat()
                found_credentials.append({
                    "key": key, "value": entry["value"],
                    "description": entry.get("description", ""),
                    "match_type": "keyword_match"
                })

        if found_credentials:
            self._save()
            msg = f"找到 {len(found_credentials)} 条与 {site_key} 相关的凭证"
        else:
            msg = f"未找到与 {site_key} 相关的凭证"

        return {
            "found": len(found_credentials) > 0,
            "site_key": site_key,
            "credentials": found_credentials,
            "message": msg
        }

    def get_all_credentials_summary(self) -> str:
        creds = []
        for key, entry in self.memories.items():
            if entry.get("category") == "credential":
                desc = entry.get("description", "")
                creds.append(f"  - {key}: {desc}" if desc else f"  - {key}")
        if not creds:
            return ""
        return "已存储的凭证:\n" + "\n".join(creds)

    def has_credentials(self) -> bool:
        return any(
            entry.get("category") == "credential"
            for entry in self.memories.values()
        )

    # ==================== ★★★ v8.0: SOP 文本指南记忆核心 ★★★ ====================

    def store_sop(self, url_pattern: str, intent: str,
                  guide_text: str,
                  source: str = "auto_distill",
                  confidence: Optional[float] = None,
                  priority: Optional[int] = None,
                  interface_signature: str = "") -> Dict[str, Any]:
        """
        Store or update a text SOP.

        SOP memory is structured JSON, not a flat note. Metadata is used for
        conflict resolution: source/priority/confidence decide retrieval order,
        while success/failure counters allow stale web-interface knowledge to be
        demoted without deleting the original record.
        """
        domain_key = self._url_pattern_to_key(url_pattern)
        sop_key = f"sop_{domain_key}"
        now = datetime.now().isoformat()
        version = datetime.now().strftime("%Y%m%d_%H%M%S")

        existing = None
        if sop_key in self.memories:
            existing = self._parse_sop_json(self.memories[sop_key].get("value", ""))

        if confidence is None:
            confidence = 0.95 if source in ("expert", "manual") else 0.70
        if priority is None:
            priority = 90 if source in ("expert", "manual") else 50

        sop_value = json.dumps({
            "url_pattern": url_pattern,
            "intent": intent,
            "guide_text": guide_text,
            "source": source,
            "priority": priority,
            "confidence": float(confidence),
            "version": version,
            "created_at": existing.get("created_at", now) if existing else now,
            "last_verified": now,
            "success_count": int(existing.get("success_count", 0)) if existing else 0,
            "failure_count": 0,
            "stale": False,
            "interface_signature": interface_signature or (existing.get("interface_signature", "") if existing else ""),
        }, ensure_ascii=False)

        is_update = sop_key in self.memories
        result = self.store(
            key=sop_key, value=sop_value,
            category="sop",
            description=f"[SOP] {intent} ({url_pattern})",
        )

        action = "updated" if is_update else "created"
        print(f"[SOP] {action}: {sop_key} - {intent}")
        return {**result, "action": action, "key": sop_key}

    def get_sop_for_url(self, current_url: str) -> Optional[Dict[str, Any]]:
        """
        根据当前 URL 匹配最佳 SOP (文本指南)。
        仅匹配 category="sop" 的记录。

        Returns:
            匹配成功: {"url_pattern": "...", "intent": "...", "guide_text": "...", "memory_key": "..."}
            未匹配:    None
        """
        if not current_url:
            return None

        best_match = None
        best_score = 0

        for key, entry in self.memories.items():
            if entry.get("category") != "sop":
                continue

            raw_value = entry.get("value", "")
            sop_data = self._parse_sop_json(raw_value)
            if not sop_data:
                continue

            url_pattern = sop_data.get("url_pattern", "")
            if not url_pattern:
                continue

            match_score = self._match_url_pattern(current_url, url_pattern)
            if match_score <= 0:
                continue

            priority = float(sop_data.get("priority", 50))
            confidence = float(sop_data.get("confidence", 0.7))
            failure_count = int(sop_data.get("failure_count", 0))
            success_count = int(sop_data.get("success_count", 0))
            stale_penalty = 80 if sop_data.get("stale") else 0
            source_bonus = 25 if sop_data.get("source") in ("expert", "manual") else 0
            score = match_score + priority + (confidence * 20) + source_bonus + min(success_count, 5) - (failure_count * 15) - stale_penalty

            if score > best_score:
                best_score = score
                best_match = {
                    **sop_data,
                    "memory_key": key,
                    "match_score": match_score,
                    "retrieval_score": score,
                    "conflict_policy": "live_dom > expert/manual SOP > distilled SOP; stale/failing SOPs are demoted",
                }

        if best_match:
            mem_key = best_match["memory_key"]
            if mem_key in self.memories:
                self.memories[mem_key]["access_count"] = \
                    self.memories[mem_key].get("access_count", 0) + 1
                self.memories[mem_key]["last_accessed"] = datetime.now().isoformat()
                self._save()
            print(f"[SOP] matched: {best_match.get('url_pattern')} "
                  f"(score={best_score}, intent={best_match.get('intent', '?')})")
            return best_match

        return None

    def mark_sop_result(self, memory_key: str, success: bool,
                        interface_signature: str = "",
                        note: str = "") -> Dict[str, Any]:
        """Record runtime feedback for a matched SOP.

        Repeated failures mark an SOP stale so current DOM exploration and other
        memories can take precedence after a provider interface changes.
        """
        if memory_key not in self.memories:
            return {"success": False, "error": f"SOP not found: {memory_key}"}
        entry = self.memories[memory_key]
        sop_data = self._parse_sop_json(entry.get("value", ""))
        if not sop_data:
            return {"success": False, "error": f"Invalid SOP value: {memory_key}"}

        now = datetime.now().isoformat()
        if success:
            sop_data["success_count"] = int(sop_data.get("success_count", 0)) + 1
            sop_data["failure_count"] = 0
            sop_data["stale"] = False
            sop_data["last_verified"] = now
            if interface_signature:
                sop_data["interface_signature"] = interface_signature
        else:
            sop_data["failure_count"] = int(sop_data.get("failure_count", 0)) + 1
            sop_data["last_failed"] = now
            if note:
                sop_data["last_failure_note"] = note[:500]
            if sop_data["failure_count"] >= 2:
                sop_data["stale"] = True
                sop_data["confidence"] = max(0.1, float(sop_data.get("confidence", 0.7)) - 0.2)

        entry["value"] = json.dumps(sop_data, ensure_ascii=False)
        entry["updated_at"] = now
        self._save()
        return {"success": True, "memory_key": memory_key, "sop_success": success, "stale": sop_data.get("stale", False)}

    def list_sops(self) -> List[Dict[str, Any]]:
        """列出所有已存储的 SOP 文本指南"""
        sops = []
        for key, entry in self.memories.items():
            if entry.get("category") != "sop":
                continue
            try:
                parsed = json.loads(entry.get("value", "{}"))
                guide_text = parsed.get("guide_text", "")
                if not guide_text:
                    continue  # 跳过没有 guide_text 的旧版记录
                sops.append({
                    "key": key,
                    "url_pattern": parsed.get("url_pattern", ""),
                    "intent": parsed.get("intent", ""),
                    "guide_length": len(guide_text),
                    "source": parsed.get("source", "unknown"),
                    "version": parsed.get("version", ""),
                    "priority": parsed.get("priority", 50),
                    "confidence": parsed.get("confidence", 0.7),
                    "success_count": parsed.get("success_count", 0),
                    "failure_count": parsed.get("failure_count", 0),
                    "stale": parsed.get("stale", False),
                    "last_verified": parsed.get("last_verified", ""),
                    "access_count": entry.get("access_count", 0),
                    "last_accessed": entry.get("last_accessed", ""),
                })
            except (json.JSONDecodeError, TypeError):
                continue
        return sops

    def delete_sop(self, url_pattern: str) -> Dict[str, Any]:
        """根据 url_pattern 删除对应的 SOP"""
        domain_key = self._url_pattern_to_key(url_pattern)
        sop_key = f"sop_{domain_key}"
        return self.delete(sop_key)

    def get_sop_summary(self) -> str:
        """获取所有 SOP 的摘要文本, 用于注入 System Prompt"""
        sops = self.list_sops()
        if not sops:
            return ""
        lines = ["已存储的 SOP 文本操作指南:"]
        for sop in sops:
            lines.append(
                f"  - [{sop['url_pattern']}] {sop['intent']} "
                f"(指南{sop['guide_length']}字, 来源:{sop['source']}, "
                f"使用{sop['access_count']}次)"
            )
        return "\n".join(lines)

    @staticmethod
    def _url_pattern_to_key(url_pattern: str) -> str:
        """将 url_pattern 转为安全的 key 后缀"""
        # "urs.earthdata.nasa.gov/*" → "urs_earthdata_nasa_gov"
        clean = url_pattern.lower().strip()
        for prefix in ("https://", "http://", "regex:"):
            if clean.startswith(prefix):
                clean = clean[len(prefix):]
        clean = re.sub(r'[^a-z0-9.]', '_', clean)
        clean = re.sub(r'_+', '_', clean).strip('_')
        return clean[:60]


class ShortTermMemory:
    """短期记忆 - 会话级上下文缓存
    ★ v4.3 修复:
      1. get_context_summary 增加长度限制
      2. get_fingerprint: 用于检测上下文是否已变化（防重复注入）
    """

    def __init__(self, max_items: int = 50):
        self.max_items = max_items
        self.items: List[Dict[str, Any]] = []
        self._last_summary_hash: str = ""  # ★ 上次摘要的哈希

    def add(self, event_type: str, data: Dict[str, Any]):
        self.items.append({
            "type": event_type,
            "data": data,
            "timestamp": datetime.now().isoformat()
        })
        if len(self.items) > self.max_items:
            self.items = self.items[-self.max_items:]

    def get_recent(self, event_type: Optional[str] = None,
                   count: int = 10) -> List[Dict[str, Any]]:
        filtered = self.items
        if event_type:
            filtered = [i for i in filtered if i["type"] == event_type]
        return filtered[-count:]

    def get_context_summary(self, max_length: int = 500) -> str:
        downloads = [i for i in self.items if i["type"] == "download"]
        pages = [i for i in self.items if i["type"] == "page_visit"]
        searches = [i for i in self.items if i["type"] == "search"]
        errors = [i for i in self.items if i["type"] == "error"]
        parts = []
        if downloads:
            files = [d["data"].get("filename", "?") for d in downloads[-5:]]
            parts.append(f"最近下载: {', '.join(files)}")
        if pages:
            urls = [p["data"].get("url", "?")[:50] for p in pages[-3:]]
            parts.append(f"最近访问: {', '.join(urls)}")
        if searches:
            queries = [s["data"].get("query", "?") for s in searches[-3:]]
            parts.append(f"最近搜索: {', '.join(queries)}")
        if errors:
            err_msgs = [e["data"].get("message", "?")[:50] for e in errors[-2:]]
            parts.append(f"最近错误: {', '.join(err_msgs)}")
        summary = "; ".join(parts) if parts else "（暂无上下文）"
        if len(summary) > max_length:
            summary = summary[:max_length] + "..."
        return summary

    def get_fingerprint(self) -> str:
        """★ v4.3 新增: 返回当前状态的指纹，用于检测变化"""
        import hashlib
        summary = self.get_context_summary()
        return hashlib.md5(summary.encode()).hexdigest()[:8]

    def clear(self):
        self.items.clear()
        self._last_summary_hash = ""

    # ==================== ★★★ v8.0: UI 点击流导出 (供文本SOP提炼引擎使用) ★★★ ====================

    def export_action_trace(self, since_timestamp: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        导出近期的浏览器操作流水 (page_visit + browser_action 事件)，
        供 LLM 将其提炼为自然语言操作指南。

        Args:
            since_timestamp: ISO 时间戳, 只导出此时间之后的事件

        Returns:
            [{"type": "navigate", "url": "...", "timestamp": "..."},
             {"type": "act", "ref": "e5", "action_type": "click", "element_name": "Login", ...},
             ...]
        """
        trace = []
        for item in self.items:
            ts = item.get("timestamp", "")
            if since_timestamp and ts < since_timestamp:
                continue

            event_type = item.get("type", "")
            data = item.get("data", {})

            if event_type == "page_visit":
                trace.append({
                    "type": "navigate",
                    "url": data.get("url", ""),
                    "action": data.get("action", "navigate"),
                    "timestamp": ts,
                })
            elif event_type == "browser_action":
                trace.append({
                    "type": "act",
                    "ref": data.get("ref", ""),
                    "action_type": data.get("action_type", "click"),
                    "element_name": data.get("element_name", ""),
                    "element_role": data.get("element_role", ""),
                    "text": data.get("text", ""),
                    "key": data.get("key", ""),
                    "url_before": data.get("url_before", ""),
                    "url_after": data.get("url_after", ""),
                    "timestamp": ts,
                })
            elif event_type == "download":
                trace.append({
                    "type": "download_completed",
                    "filename": data.get("filename", ""),
                    "url": data.get("url", ""),
                    "timestamp": ts,
                })

        return trace