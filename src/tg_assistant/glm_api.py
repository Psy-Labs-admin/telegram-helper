"""One bounded API attempt; any recovery belongs to the authorized caller."""
import json
import requests

ENDPOINT = 'https://api.z.ai/api/paas/v4/chat/completions'
MODEL = 'glm-5.3-flash'
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class GLMError(RuntimeError):
    """Allowlisted diagnostics, never provider text, bodies or transport exceptions."""
    RETRYABLE = frozenset({'rate_limit', 'provider_unavailable', 'transport',
                           'invalid_response', 'empty_response', 'truncated'})
    FATAL = frozenset({'missing_key', 'invalid_request', 'auth', 'forbidden', 'model_unavailable'})
    KNOWN = RETRYABLE | FATAL | {'unknown', 'response_too_large', 'incomplete', 'tools'}

    def __init__(self, message, *, code='unknown', retry_after=0):
        super().__init__(message)
        self.code = code if code in self.KNOWN else 'unknown'
        self.retryable = self.code in self.RETRYABLE
        self.fatal = self.code in self.FATAL
        self.outcome_unknown = self.code in {'transport', 'provider_unavailable', 'invalid_response'}
        try:
            self.retry_after = max(0, min(30, int(retry_after)))
        except (ValueError, TypeError, OverflowError):
            self.retry_after = 0


def send(body, key):
    """Send exact UTF-8 bytes once; the HTTP client never retries."""
    if not isinstance(body, bytes) or not isinstance(key, str) or not key.strip():
        raise GLMError('Не настроен ключ Z.ai. Введите его в локальном мастере.', code='missing_key')
    try:
        payload = json.loads(body)
        if payload.get('model') != MODEL or 'tools' in payload or payload.get('stream') is not False:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise GLMError('Некорректный подтверждённый пакет.', code='invalid_request') from None
    try:
        with requests.Session() as session:
            session.trust_env = False
            # Explicit zero retries; proxies/netrc/environment cannot redirect secrets.
            session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            with session.post(ENDPOINT, data=body,
                              headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
                              timeout=(10, 240), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    errors = {401: 'Z.ai не принял ключ API. Обновите его в локальном мастере.',
                              403: 'У ключа Z.ai нет доступа к этой модели. Проверьте права в Z.ai.',
                              429: 'Z.ai ограничил запросы или исчерпана квота. Проверьте баланс и лимиты.',
                              400: 'Z.ai не принял параметры запроса. Проверьте доступность GLM-5.3-Flash.',
                              404: 'GLM-5.3-Flash недоступна на этом API. Проверьте доступ к модели в Z.ai.'}
                    code = {401: 'auth', 403: 'forbidden', 429: 'rate_limit',
                            400: 'invalid_request', 404: 'model_unavailable'}.get(response.status_code)
                    if code is None:
                        code = 'provider_unavailable' if 500 <= response.status_code <= 599 else 'invalid_request'
                    raise GLMError(errors.get(response.status_code, 'Z.ai не принял запрос.'),
                                   code=code, retry_after=response.headers.get('Retry-After', 0))
                chunks = []; size = 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise GLMError('Ответ Z.ai превысил допустимый размер.', code='response_too_large')
                    chunks.append(chunk)
        result = json.loads(b''.join(chunks))
        choice = result['choices'][0]
        finish_reason = choice.get('finish_reason')
        if finish_reason not in ('stop', 'length'):
            raise GLMError('Z.ai не подтвердил завершение ответа.', code='incomplete')
        message = choice['message']
        if message.get('tool_calls'):
            raise GLMError('Модель запросила инструменты; дополнительная отправка остановлена.', code='tools')
        # A valid-looking JSON prefix is still incomplete when output was cut off.
        # Plain chat keeps its existing explicit warning; structured extraction fails closed.
        if finish_reason == 'length' and payload.get('response_format', {}).get('type') == 'json_object':
            raise GLMError('GLM не завершила ответ: достигнут лимит вывода.', code='truncated')
        answer = message.get('content')
        if not isinstance(answer, str) or not answer.strip():
            raise GLMError('Z.ai вернул пустой ответ.', code='empty_response')
        if finish_reason == 'length':
            answer += '\n\nОтвет модели сокращён: достигнут лимит вывода. Это неполный ответ; автоматическое продолжение отключено.'
        usage = result.get('usage', {})
        usage = {k: v for k, v in usage.items() if k in ('prompt_tokens', 'completion_tokens', 'total_tokens') and isinstance(v, int)} if isinstance(usage, dict) else {}
        return answer, usage
    except GLMError:
        raise
    except requests.RequestException:
        raise GLMError('Нет подтверждённого ответа Z.ai: соединение прервалось или истекло время ожидания.',
                       code='transport') from None
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise GLMError('Z.ai вернул ответ в неподдерживаемом формате.', code='invalid_response') from None
    except Exception:
        # Provider errors, request exceptions and malformed JSON may contain secrets.
        raise GLMError('Запрос Z.ai завершился без подтверждённого результата. Автоповтор отключён; проверьте расход в Z.ai.') from None
