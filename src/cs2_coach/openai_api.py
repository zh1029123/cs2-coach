"""One stateless OpenAI Responses request, strict report output and explicit USD usage."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import time
from urllib.parse import urlsplit

import httpx

from .report_schema import strict_schema

MODEL = 'gpt-6.2-sol'
EFFORT = 'medium'
PRICING_DATES = {'gpt-6.1-sol': '2026-11-04', 'gpt-6.2-sol': '2026-11-18'}
LONG_CONTEXT_INPUT_TOKENS = 272_000


def endpoint(config):
    base = (config.get('base_url') or 'https://api.openai.com/v1').rstrip('/')
    url = urlsplit(base)
    if url.scheme != 'https' or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError('OpenAI API地址必须是无凭据和查询参数的HTTPS Base URL')
    return base


def usage_of(raw):
    raw = raw if isinstance(raw, dict) else {}
    details = raw.get('input_tokens_details') if isinstance(raw.get('input_tokens_details'), dict) else {}
    output = raw.get('output_tokens_details') if isinstance(raw.get('output_tokens_details'), dict) else {}
    writes = details.get('cache_write_tokens_details') if isinstance(details.get('cache_write_tokens_details'), dict) else {}
    def number(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    return {'input_tokens': number(raw.get('input_tokens')), 'output_tokens': number(raw.get('output_tokens')),
            'cached_input_tokens': number(details.get('cached_tokens')),
            'cache_write_input_tokens': number(details.get('cache_write_tokens')),
            'cache_write_30m_tokens': number(writes.get('ttl_30m_tokens')),
            'cache_write_12h_tokens': number(writes.get('ttl_12h_tokens')),
            'reasoning_output_tokens': number(output.get('reasoning_tokens'))}


def estimate_cost(usage, model=MODEL, service_tier=None):
    if (model not in PRICING_DATES or service_tier not in (None, 'default', 'standard') or
            not all(isinstance(usage.get(key), int) and not isinstance(usage[key], bool) and usage[key] >= 0
                    for key in ('input_tokens', 'output_tokens'))):
        return None
    reads = usage.get('cached_input_tokens', 0)
    writes = usage.get('cache_write_input_tokens', 0)
    write12 = usage.get('cache_write_12h_tokens', 0)
    write30 = usage.get('cache_write_30m_tokens', 0)
    if write30 + write12 == 0:
        write30 = writes  # The request explicitly selects the documented 30m retention.
    ordinary = usage.get('input_tokens', 0) - reads - writes
    if ordinary < 0 or write30 + write12 != writes:
        return None
    input_cost = (ordinary * 2 + reads * .1 + write30 * 2.5 + write12 * 5) / 1_000_000
    output_cost = usage.get('output_tokens', 0) * 10 / 1_000_000  # Reasoning is already a subset.
    if usage['input_tokens'] > LONG_CONTEXT_INPUT_TOKENS:
        input_cost *= 2
        output_cost *= 1.5
    return {'currency': 'USD', 'scope': 'request', 'input': round(input_cost, 8),
            'output': round(output_cost, 8), 'total': round(input_cost + output_cost, 8),
            'pricing_date': PRICING_DATES[model], 'service_tier': 'standard',
            'note': '官方Standard估算；含思考及缓存读写，实际以账单为准'}


def preflight_openai(config, client=None):
    if not config.get('api_key'):
        raise ValueError('OpenAI API密钥尚未配置，未发出模型请求')
    endpoint(config)
    if config.get('reasoning_effort', EFFORT) not in {'low', 'medium', 'high', 'xhigh', 'max'}:
        raise ValueError('OpenAI思考强度配置无效')
    if client is None:
        with httpx.Client(timeout=20, follow_redirects=False) as owned:
            return preflight_openai(config, owned)
    response = client.get(endpoint(config) + '/models/' + config.get('model', MODEL),
                          headers={'Authorization': 'Bearer ' + config['api_key'], 'User-Agent': 'cs2-coach/1.0'})
    if response.status_code != 200:
        raise RuntimeError(f'OpenAI模型访问检查失败（HTTP {response.status_code}），未发出模型请求')
    return True


def _http_failure(response):
    status = response.status_code
    common = {'status': 'failed', 'retryable': False, 'http_status': status,
              'request_rejected': status in (400, 401, 403, 404, 422, 429)}
    if status == 429:
        try:
            code = (response.json().get('error') or {}).get('code')
        except (ValueError, AttributeError):
            code = None
        exhausted = code in {'insufficient_quota', 'billing_hard_limit_reached', 'usage_limit_reached'}
        result = {**common, 'error_code': 'api_usage_limit' if exhausted else 'api_rate_limit',
                  'failure_reasons': ['quota_or_rate_limit'], 'request_rejected': True,
                  'retryable': True, 'deferred': True,
                  'error': 'OpenAI额度暂不可用，报告排队等待恢复' if exhausted else 'OpenAI请求被限流，报告排队等待冷却'}
        try:
            header = response.headers.get('Retry-After', '0')
            try:
                delay = float(header)
            except ValueError:
                delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
            if math.isfinite(delay):
                result['retry_after_seconds'] = max(0, delay)
        except (ValueError, TypeError, OverflowError):
            pass
        return result
    if status in (401, 403):
        return {**common, 'error_code': 'api_authentication', 'failure_reasons': ['authentication'],
                'error': 'OpenAI认证或访问权限异常，请检查配置'}
    if status in (400, 404, 422):
        return {**common, 'error_code': 'api_configuration', 'failure_reasons': ['model_unavailable'],
                'error': f'OpenAI模型或请求结构不可用（HTTP {status}），未自动更换模型'}
    return {**common, 'error_code': 'api_execution_unknown', 'error': 'OpenAI服务响应异常，执行及费用未知；未自动重发'}


TRANSPORT_FAILURES = {
    httpx.ConnectTimeout: ('connect_timeout', '连接超时'),
    httpx.ReadTimeout: ('read_timeout', '等待响应超时'),
    httpx.WriteTimeout: ('write_timeout', '发送请求超时'),
    httpx.PoolTimeout: ('pool_timeout', '等待连接超时'),
    httpx.ConnectError: ('connect_error', '连接失败'),
    httpx.ReadError: ('read_error', '读取响应时连接异常'),
    httpx.WriteError: ('write_error', '写入请求时连接异常'),
    httpx.RemoteProtocolError: ('remote_protocol_error', '响应连接或协议异常'),
    httpx.ProxyError: ('proxy_error', '代理连接异常'),
}
TRANSIENT_TRANSPORT_ERRORS = frozenset(
    kind for error, (kind, _) in TRANSPORT_FAILURES.items() if error is not httpx.ProxyError
)


def call_openai(config, payload, client=None):
    if client is None:
        with httpx.Client(timeout=httpx.Timeout(config.get('timeout', 300), connect=20), follow_redirects=False) as owned:
            return call_openai(config, payload, owned)
    from .coach import CoachReport, SYSTEM_PROMPT, decode_report
    from .analysis_review import model_input
    model, prompt, decoder = CoachReport, SYSTEM_PROMPT, decode_report
    if config.get('report_kind') == 'crossmatch':
        from .crossmatch import CrossReport, SYSTEM_PROMPT as cross_prompt, decode_report as cross_decode
        model, prompt, decoder = CrossReport, cross_prompt, cross_decode
    body = {'model': config.get('model', MODEL), 'store': False, 'service_tier': 'default',
            'reasoning': {'effort': config.get('reasoning_effort', EFFORT)},
            'max_output_tokens': config.get('max_output_tokens', 12000),
            'prompt_cache_options': {'mode': 'explicit', 'ttl': '30m'},
            'input': [{'role': 'developer', 'content': [{'type': 'input_text', 'text': prompt,
                       'prompt_cache_breakpoint': {'mode': 'explicit'}}]},
                      {'role': 'user', 'content': [{'type': 'input_text', 'text': json.dumps(model_input(payload), ensure_ascii=False, separators=(',', ':'))}]}],
            'text': {'verbosity': 'low', 'format': {'type': 'json_schema', 'name': 'cs2_coach_report',
                     'schema': strict_schema(model), 'strict': True}}}
    started = time.monotonic()
    try:
        response = client.post(endpoint(config) + '/responses', json=body,
                               headers={'Authorization': 'Bearer ' + config['api_key'], 'User-Agent': 'cs2-coach/1.0'})
    except httpx.TransportError as exc:
        kind, reason = TRANSPORT_FAILURES.get(type(exc), ('transport_error', '传输异常'))
        elapsed = round(time.monotonic() - started, 3)
        return {'status': 'failed', 'error_code': 'api_execution_unknown', 'retryable': False,
                'transport_error': kind, 'elapsed_seconds': elapsed,
                'error': f'OpenAI{reason}（{elapsed:.1f} 秒），结果及费用未知'}
    envelope = {'provider': 'openai', 'billing': 'api_usage', 'model_requested': config.get('model', MODEL),
                'reasoning_effort': config.get('reasoning_effort', EFFORT),
                'elapsed_seconds': round(time.monotonic() - started, 3), 'received_at': datetime.now(timezone.utc).isoformat()}
    if response.status_code != 200:
        return {**envelope, **_http_failure(response)}
    try:
        data = response.json()
    except ValueError:
        return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_execution_unknown',
                'error': 'OpenAI响应无法确认完整结果；未自动重发'}
    if not isinstance(data, dict):
        return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_execution_unknown',
                'error': 'OpenAI响应结构无法确认；未自动重发'}
    raw_usage = data.get('usage')
    usage = usage_of(raw_usage)
    known_usage = isinstance(raw_usage, dict) and all(isinstance(raw_usage.get(key), int)
        and not isinstance(raw_usage[key], bool) and raw_usage[key] >= 0 for key in ('input_tokens', 'output_tokens'))
    envelope.update(response_id=data.get('id'), returned_model=data.get('model'), usage=usage if known_usage else {},
                    cost_estimate=estimate_cost(usage, config.get('model', MODEL), data.get('service_tier')) if known_usage else None)
    texts = []
    for item in data.get('output') or []:
        if item.get('type') == 'reasoning':
            continue  # Never persist the chain of thought.
        if item.get('type') != 'message':
            return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_unexpected_output',
                    'error': 'OpenAI返回非报告内容，已保留请求记录'}
        for part in item.get('content') or []:
            if part.get('type') == 'refusal':
                return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_refused',
                        'error': 'OpenAI未生成本次报告，未自动重发'}
            if part.get('type') == 'output_text':
                texts.append(part.get('text') or '')
    status = data.get('status')
    if status not in ('completed', 'incomplete'):
        return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_execution_unknown',
                'error': 'OpenAI请求未确认完成；未自动重发'}
    if status == 'incomplete' and (data.get('incomplete_details') or {}).get('reason') != 'max_output_tokens':
        return {**envelope, 'status': 'failed', 'retryable': False, 'error_code': 'api_incomplete',
                'error': 'OpenAI未完成报告，原因未确认；未自动重发'}
    finish = 'stop' if status == 'completed' else 'length'
    return {**envelope, 'finish_reason': finish,
            **decoder(''.join(texts), payload['evidence'], finish,
                      quality=payload.get('quality_version', False))}
