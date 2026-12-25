import base64
import json
import re
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from openai import OpenAI

# 加载环境变量
load_dotenv()

# NVIDIA NIM 托管的 OpenAI 兼容端点
DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"

# 题目名称中常见的前缀噪声（模型偶尔会返回整句话）
_TARGET_PREFIX_PATTERN = re.compile(
    r'^(图中是|图中的|图片中是|图片中的|图片里是|图片里的|这张图片?是|这是|该图是|答案是|物体名称是|名称是)'
)
_TARGET_QUANTIFIER_PATTERN = re.compile(r'^(一个|一只|一张|一把|一条|一台|一辆|一双|一部|一副)')

# _chat 的重试策略按这两组常量把异常分流
_RATE_LIMIT_STATUS = 429
_TRANSIENT_STATUS = frozenset({500, 502, 503, 529})
_CLIENT_ERROR_STATUS = frozenset({400, 401, 403, 404, 422})
_MODEL_BUSY_CODE = 1305
_RATE_LIMIT_TEXT = ("rate limit", "too many requests", "quota", "限流")
_TRANSIENT_TEXT = ("overload", "unavailable", "busy", "繁忙", "不可用")


def _error_status_code(err):
    """取异常的 HTTP 状态码，取不到返回 None"""
    for attr in ("status_code", "http_status"):
        value = getattr(err, attr, None)
        if isinstance(value, int):
            return value
    value = getattr(getattr(err, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


def _error_code(err):
    """取厂商私有错误码（如 NVIDIA 的 1305 表示模型繁忙）"""
    value = getattr(err, "code", None)
    return value if isinstance(value, int) else None


def _error_text(err):
    """把异常文本与响应体拼成小写串，仅用于没有状态码时的文本兜底判定"""
    parts = [str(err)]
    body = getattr(err, "body", None)
    if isinstance(body, dict):
        parts.append(json.dumps(body, ensure_ascii=False))
    return " ".join(parts).lower()


def is_timeout_error(err):
    """判断异常是否为请求超时（上游无响应）

    命中该判定的异常不占用重试次数，_chat 直接切换到下一个模型。
    """
    if "timeout" in type(err).__name__.lower():
        return True
    text = _error_text(err)
    return "timed out" in text or "timeout" in text


def _retry_after_seconds(err):
    """读服务端 Retry-After 的秒数；缺失或为 HTTP 日期格式时返回 None"""
    headers = getattr(getattr(err, "response", None), "headers", None)
    if not headers:
        return None
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def classify_error(err):
    """按状态码与错误码给异常分类，取值 timeout / rate_limited / transient / client / other"""
    if is_timeout_error(err):
        return "timeout"
    status = _error_status_code(err)
    if status == _RATE_LIMIT_STATUS:
        return "rate_limited"
    if status in _TRANSIENT_STATUS:
        return "transient"
    if status in _CLIENT_ERROR_STATUS:
        return "client"
    if _error_code(err) == _MODEL_BUSY_CODE:
        return "transient"
    text = _error_text(err)
    if any(word in text for word in _RATE_LIMIT_TEXT):
        return "rate_limited"
    if any(word in text for word in _TRANSIENT_TEXT):
        return "transient"
    return "other"


def clean_target_name(text):
    """把模型返回的题目文本收敛成一个干净的物体名称"""
    if not text:
        return ""

    name = text.strip().splitlines()[0].strip()
    for _ in range(3):
        new_name = _TARGET_PREFIX_PATTERN.sub("", name).strip()
        new_name = _TARGET_QUANTIFIER_PATTERN.sub("", new_name).strip()
        if new_name == name:
            break
        name = new_name

    name = re.sub(r'[^\w]', '', name)
    return name[:20]


class AIService:
    """AI服务类，封装所有AI调用逻辑"""

    def __init__(self):
        """初始化AI服务，从环境变量读取配置"""
        self.api_key = os.getenv("NVIDIA_API_KEY", "")
        self.model_vision = os.getenv("NVIDIA_MODEL_VISION", "nvidia/nemotron-3.5-super-vl-120b-a12b")
        # 视觉备用模型：主模型限流/繁忙（429、5xx）时自动切换
        self.model_vision_fallback = os.getenv("NVIDIA_MODEL_VISION_FALLBACK", "qwen/qwen4-35b-a3b")
        self.model_text = os.getenv("NVIDIA_MODEL_TEXT", "z-ai/glm-5.3-flash")
        self.base_url = (os.getenv("NVIDIA_BASE_URL", "") or DEFAULT_BASE_URL).strip()

        try:
            self.max_retries = max(0, int(os.getenv("AI_CALL_MAX_RETRIES", "2").strip()))
        except Exception:
            self.max_retries = 2

        try:
            self.cell_workers = max(1, int(os.getenv("AI_CELL_WORKERS", "3").strip()))
        except Exception:
            self.cell_workers = 3

        try:
            self.request_timeout = max(5, int(os.getenv("AI_CALL_TIMEOUT_SECONDS", "25").strip()))
        except Exception:
            self.request_timeout = 25

        try:
            self.chat_budget = max(10, int(os.getenv("AI_CHAT_BUDGET_SECONDS", "45").strip()))
        except Exception:
            self.chat_budget = 45

        try:
            raw_backoff = os.getenv("AI_RETRY_BACKOFF_SECONDS", "1,2").strip()
            parsed_backoff = tuple(float(item) for item in raw_backoff.split(",") if item.strip())
            self.retry_backoff = parsed_backoff or (1.0, 2.0)
        except Exception:
            self.retry_backoff = (1.0, 2.0)

        # 同一模型最多尝试次数：退避序列长度与 max_retries 取较大者
        self.attempts_per_model = max(self.max_retries + 1, len(self.retry_backoff) + 1)

        if not self.api_key:
            raise ValueError("未找到NVIDIA_API_KEY环境变量，请在.env文件中配置")

        # max_retries=0：SDK 侧不做重试，重试策略统一由 _chat 决定（两层重试会相乘放大总耗时）
        # timeout 只约束单次请求：识图不需要长时间等待，超时越快越早换模型
        self.client = OpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            timeout=self.request_timeout,
            max_retries=0,
        )

        # AMD Radeon Cloud Token Factory：可选的跨厂商备用提供商（仅中国站），留空则不启用
        amd_key = os.getenv("AMD_RADEON_API_KEY", "").strip()
        if amd_key:
            amd_base = (os.getenv("AMD_RADEON_BASE_URL", "") or "https://developer.amd.com.cn/radeon/api/v1").strip()
            self.amd_client = OpenAI(
                base_url=amd_base,
                api_key=amd_key,
                timeout=self.request_timeout,
                max_retries=0,
            )
            # 视觉模型默认 Qwen3.8-27B（官方目录确认的视觉模型），可用环境变量覆盖
            self.amd_vision_model = os.getenv("AMD_RADEON_VISION_MODEL", "").strip() or "Qwen3.8-27B"
        else:
            self.amd_client = None
            self.amd_vision_model = ""

    # ---------------- 基础调用 ----------------
    def _retry_delay(self, kind, attempt):
        """同模型重试前的等待秒数：瞬时错误走配置序列，其它错误线性递增，均带抖动"""
        if kind == "transient":
            base = self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)]
        else:
            base = 1.5 * (attempt + 1)
        return round(base * random.uniform(0.8, 1.2), 2)

    def _chat(self, model, messages, fallback_model=None, extra_body=None):
        """带重试的对话调用，返回纯文本；失败返回空串。

        按错误性质分级处置，全部受 chat_budget 秒的总时长约束：
        - 限流（429）：服务端给了 Retry-After 且余量足够时等待后重试同模型一次，否则切备用；
        - 瞬时 5xx（500/502/503/529、模型繁忙 1305）：同模型按 retry_backoff 退避重试，耗尽切备用；
        - 请求超时（上游无响应）：不重试，直接切备用模型；
        - 请求本身错误（400/401/403/404/422）：直接返回失败，不重试也不切模型；
        - 其它错误：按 max_retries 重试，耗尽后切备用模型。
        """
        models = [(self.client, model)]
        if fallback_model and fallback_model != model:
            models.append((self.client, fallback_model))
            # 视觉链路追加跨厂商兜底（仅当配置了 AMD_RADEON_API_KEY 时生效）
            if self.amd_client and self.amd_vision_model:
                models.append((self.amd_client, self.amd_vision_model))

        create_kwargs = {"messages": messages}
        if extra_body:
            create_kwargs["extra_body"] = extra_body

        deadline = time.monotonic() + self.chat_budget
        last_error = None
        last_model = model

        for index, (current_client, current_model) in enumerate(models):
            waited_retry_after = False

            for attempt in range(self.attempts_per_model):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print(f"[WARNING] 单次调用已达 {self.chat_budget}s 预算，停止重试 ({current_model})")
                    break
                try:
                    response = current_client.chat.completions.create(
                        model=current_model,
                        **create_kwargs,
                    )
                    if index > 0:
                        print(f"[INFO] 备用模型 {current_model} 调用成功")
                    return (response.choices[0].message.content or "").strip()
                except Exception as e:
                    last_error = e
                    last_model = current_model
                    kind = classify_error(e)
                    remaining = deadline - time.monotonic()

                    if kind == "client":
                        print(f"[ERROR] 请求本身被拒绝，重试与换模型都不适用 ({current_model}): {e}")
                        print(f"[ERROR] AI API 调用失败 ({last_model}): {last_error}")
                        return ""

                    if kind == "timeout":
                        print(f"[WARNING] AI 调用超时 ({current_model}): "
                              f"{self.request_timeout}s 内无响应，切换下一个模型")
                        break

                    if kind == "rate_limited":
                        wait_seconds = _retry_after_seconds(e)
                        if wait_seconds is not None and not waited_retry_after and wait_seconds + 2 < remaining:
                            waited_retry_after = True
                            print(f"[WARNING] {current_model} 限流，按 Retry-After 等待 {wait_seconds:.1f}s 后重试")
                            time.sleep(wait_seconds)
                            continue
                        print(f"[WARNING] {current_model} 限流，切换到下一个模型")
                        break

                    delay = self._retry_delay(kind, attempt)
                    if attempt + 1 < self.attempts_per_model and delay + 2 < remaining:
                        print(f"[WARNING] AI 调用失败 {attempt + 1}/{self.attempts_per_model} "
                              f"({current_model}): {e}；{delay:.1f}s 后重试")
                        time.sleep(delay)
                        continue
                    print(f"[WARNING] AI 调用失败 {attempt + 1}/{self.attempts_per_model} "
                          f"({current_model}): {e}")
                    break

        print(f"[ERROR] AI API 调用失败 ({last_model}): {last_error}")
        return ""

    def safe_parse_json(self, text):
        """强力解析 AI 返回的 JSON 列表"""
        if not text:
            return None
        try:
            # 去掉 markdown 代码围栏，模型经常返回 ```json ... ```
            cleaned = re.sub(r'```[a-zA-Z]*', '', text).replace('```', '').strip()
            match = re.search(r'\[.*\]', cleaned, re.DOTALL)
            if match:
                return json.loads(match.group())
            return json.loads(cleaned)
        except Exception:
            return None

    def call_vision(self, image_bytes, prompt):
        """调用多模态模型，image_bytes 支持单张图或图片列表"""
        images = image_bytes if isinstance(image_bytes, (list, tuple)) else [image_bytes]
        content = [{"type": "text", "text": prompt}]
        for img in images:
            if not img:
                continue
            b64 = base64.b64encode(img).decode('utf-8')
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})

        return self._chat(
            self.model_vision,
            [{"role": "user", "content": content}],
            fallback_model=self.model_vision_fallback,
            # 识图只要一个名称或坐标，关掉思考链：省 token、降延迟、减少超时
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

    # ---------------- 九宫格识别 ----------------
    def recognize_tip_object(self, tip_img_bytes):
        """识别题目提示图中的物体名称"""
        prompt = (
            "这是验证码的题目提示图，图中只有一个物体。\n"
            "只回答该物体的中文名称（2-6个字），不要句子、不要标点、不要解释。"
        )
        raw = self.call_vision(tip_img_bytes, prompt)
        target = clean_target_name(raw)
        print(f"[AI] 题目识别原始输出: {raw!r} -> 清洗后: {target!r}")
        return target

    def select_matching_cells(self, target, grid_img_bytes):
        """整图直选：把完整九宫格交给视觉模型，直接返回命中格子编号"""
        if not target:
            return []

        prompt = (
            f"这是一张 3x3 九宫格验证码图片，格子编号规则：第一行从左到右为 1、2、3，"
            f"第二行为 4、5、6，第三行为 7、8、9。\n"
            f"请找出其中内容是【{target}】的所有格子编号（同一物体的不同角度、不同材质、"
            f"玩具或模型也算命中）。\n"
            f"要求：只返回一个 JSON 整数数组，例如 [1, 5]；没有任何格子命中时返回 []；"
            f"不要输出解释文字。"
        )
        raw = self.call_vision(grid_img_bytes, prompt)
        print(f"[AI] 整图直选原始输出: {raw!r}")
        parsed = self.safe_parse_json(raw)
        return parsed if isinstance(parsed, list) else []

    def describe_cell(self, cell_img_bytes, cell_index):
        """识别单个格子的物体名称"""
        prompt = (
            "这是验证码九宫格中的一个格子。只回答格子里物体的中文名称（2-6个字）。\n"
            "如果格子是空白、纯色或看不出物体，只回答：空白。\n"
            "不要标点、不要解释、不要返回 JSON。"
        )
        raw = self.call_vision(cell_img_bytes, prompt)
        name = clean_target_name(raw) or "未知"
        print(f"[AI] 格子 {cell_index} 识别结果: {name}")
        return name

    def describe_cells(self, cell_img_bytes_list):
        """并发识别 9 个格子，返回按序排列的描述列表"""
        indexed = list(enumerate(cell_img_bytes_list, start=1))
        results = [None] * len(indexed)

        def worker(item):
            idx, img = item
            return idx, self.describe_cell(img, idx)

        with ThreadPoolExecutor(max_workers=self.cell_workers) as pool:
            for idx, name in pool.map(worker, indexed):
                results[idx - 1] = name

        return [r or "未知" for r in results]

    def identify_captcha_row(self, row_img_bytes, row_index):
        """分行识别逻辑：兼容接口；当前主流程使用逐格识别（见 describe_cells）"""
        prompt = (
            "这是验证码的一行图片，从左到右包含3个格子。请分别识别这3个格子里的物体名称，"
            "只返回一个长度为3的 JSON 字符串数组，例如：[\"猫\", \"狗\", \"汽车\"]。"
            "看不出物体的格子填 \"空白\"。不要有任何解释文字。"
        )
        res = self.call_vision(row_img_bytes, prompt)
        print(f"[AI] 第 {row_index} 行识别结果: {res}")

        parsed = self.safe_parse_json(res)
        if parsed and isinstance(parsed, list):
            while len(parsed) < 3:
                parsed.append("未知")
            return parsed[:3]
        return ["未知", "未知", "未知"]

    def semantic_match(self, target, descriptions):
        """语义裁决逻辑：基于逐格描述挑出命中编号"""
        if not target:
            return []

        items_text = "\n".join([f"{i + 1}. {d}" for i, d in enumerate(descriptions)])
        prompt = (
            f"题目是：找出九宫格中所有的【{target}】。\n"
            f"9 个格子的识别描述如下：\n{items_text}\n"
            f"判断规则：描述与题目指向同一类物体即算命中（含同义词、上下位词、"
            f"玩具或模型形态）；描述为空白/未知的格子一律不算命中。\n"
            f"只返回 JSON 整数数组，如 [1, 3, 5]；没有命中返回 []。不要解释。"
        )

        print(f"[Debug] 正在进行语义裁决，描述列表：\n{items_text}")

        content = self._chat(self.model_text, [{"role": "user", "content": prompt}])
        print(f"[AI] 语义裁决原始输出: {content}")
        parsed = self.safe_parse_json(content)
        return parsed if isinstance(parsed, list) else []

    # ---------------- 滑块识别 ----------------
    def identify_slider_gap(self, bg_img_bytes, slice_img_bytes=None):
        """识别滑块验证码的缺口位置"""
        if slice_img_bytes:
            prompt = """这是滑块验证码的两张图片：
1. 第一张是完整的背景图
2. 第二张是带缺口的拼图块

请识别出缺口在背景图中的水平位置（x坐标，单位：像素）。
缺口位置是指拼图块应该放置的位置，即背景图中缺失的那部分对应的x坐标。

只返回一个数字，表示缺口位置的x坐标（像素值），不要有任何其他文字或解释。
例如：如果缺口在100像素的位置，只返回：100"""
            result_text = self.call_vision([bg_img_bytes, slice_img_bytes], prompt)
        else:
            prompt = """这是滑块验证码的背景图。请识别出图片中缺口的位置。
缺口通常是一个不规则的形状，与周围有明显的边缘差异。

请识别出缺口在图片中的水平位置（x坐标，单位：像素）。
只返回一个数字，表示缺口位置的x坐标（像素值），不要有任何其他文字或解释。
例如：如果缺口在100像素的位置，只返回：100"""
            result_text = self.call_vision(bg_img_bytes, prompt)

        print(f"[AI] 滑块缺口识别结果（原始）: {result_text}")

        numbers = re.findall(r'\d+', result_text or "")
        if numbers:
            gap_pos = int(numbers[0])
            print(f"[AI] 识别到的缺口位置: {gap_pos}px")
            return gap_pos

        print(f"[WARNING] 无法从AI结果中提取数字: {result_text}")
        return 0