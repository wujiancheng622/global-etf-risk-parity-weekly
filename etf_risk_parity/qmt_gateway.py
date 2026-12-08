"""8001 scoped ETF gateway, adapted from Guosheng's qmt_adapter.py at 8fd7c06."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .market import ASSETS


PORT = 8001
STRATEGY_ID = "global_etf_risk_parity_weekly"
ETF_CODES = frozenset(ASSETS)
RETRY_REASONS = ('SHARED_SYMBOL_BUSY', 'SHARED_SELLABLE_INSUFFICIENT')
MANUAL_REASONS = ('POSITION_MODE_CONFLICT', 'SHARED_SECURITY_NOT_REGISTERED',
                  'broker/strategy owned shares differ; manual reconciliation needed')
PENDING_REASONS = (
    'pending snapshot quantity requires execution reconciliation before valuation',
    'local account changed during broker position observation; retry query',
    'broker reports no positions while the ledger holds shares; retry query',
)
ID = re.compile(r'[0-9A-Za-z_.:-]{1,120}\Z')


class Stop(RuntimeError):
    """A contract or account problem needs review before creating another order."""


class Wait(RuntimeError):
    """No new order is possible at this observation; recheck in the existing window."""


class Unknown(RuntimeError):
    """A request or observation has no conclusive response."""


class NotSent(Wait):
    """The local gateway client stopped before making a submission request."""


def identity(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def amount(value):
    try:
        value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise Stop('Invalid gateway or plan amount') from None
    if not value.is_finite() or value < 0:
        raise Stop('Invalid gateway or plan amount')
    return value


def quantity(value):
    if type(value) is not int or value < 0:
        raise Stop('Invalid share quantity')
    return value


@dataclass(frozen=True)
class Position:
    quantity: int
    sellable: int
    cost_amount: Decimal
    account_quantity: int
    broker_quantity: int
    account_sellable: int
    symbol_busy: bool
    blocked: bool


@dataclass(frozen=True)
class Account:
    cash: Decimal
    available_cash: Decimal
    reserved_cash: Decimal
    reserved_sale_fees: Decimal
    reserved_buy_fees: Decimal
    unsettled_sale_proceeds: Decimal
    dividend_receivable: Decimal
    market_value: Decimal
    trading_enabled: bool
    positions: dict[str, Position]
    broker_observation_at: Decimal | None = None

    @classmethod
    def parse(cls, raw, strategy_id):
        if (raw.get('strategy_id') != strategy_id or raw.get('asset_type') != 'ETF'
                or raw.get('position_mode') != 'shared' or raw.get('blocked') is not False
                or raw.get('broker_account_verified') is not True
                or type(raw.get('trading_enabled')) is not bool
                or not isinstance(raw.get('positions'), list)):
            raise Stop('Expected the verified, unblocked shared ETF strategy account')
        cash, available, reserve, sale_fees, buy_fees, unsettled, dividends, market, equity = (
            amount(raw.get(key)) for key in (
                'accounting_cash', 'available_cash', 'reserved_cash', 'reserved_sale_fees',
                'reserved_buy_fees', 'unsettled_sale_proceeds', 'dividend_receivable',
                'market_value', 'economic_equity',
            )
        )
        if cash + market != equity or reserve < sale_fees + buy_fees or available != max(0, cash - reserve - unsettled):
            raise Stop('Strategy cash, reservations or equity do not reconcile')
        positions = {}
        for row in raw['positions']:
            if not isinstance(row, dict):
                raise Stop('Invalid shared position row')
            code = row.get('security')
            if (code not in ETF_CODES or code in positions or row.get('position_mode') != 'shared'
                    or type(row.get('symbol_busy')) is not bool or type(row.get('blocked')) is not bool):
                raise Stop('Unexpected security or position mode in the strategy account')
            owned, sellable, total, broker, pool = (quantity(row.get(key)) for key in (
                'quantity', 'sellable', 'account_quantity', 'broker_quantity', 'account_sellable'))
            busy, blocked = row['symbol_busy'], row['blocked']
            cost = amount(row.get('cost_amount'))
            if (owned > total or (total != broker and not blocked) or sellable > min(owned, pool)
                    or (busy and sellable != 0) or (owned == 0 and cost != 0)):
                raise Stop(f'{code}: inconsistent shared position, cost or sellable quantity')
            positions[code] = Position(owned, sellable, cost, total, broker, pool, busy, blocked)
        observed = raw.get("broker_observation_at")
        return cls(cash, available, reserve, sale_fees, buy_fees, unsettled, dividends, market,
                   raw['trading_enabled'], positions, None if observed is None else amount(observed))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalGateway:
    """Use the dedicated strategy identity and loopback simulator for every request."""

    def __init__(self, token=None, *, write=False, opener=None):
        if token is not None and (not isinstance(token, str) or not token or token.strip() != token
                                  or '\r' in token or '\n' in token):
            raise ValueError('Invalid dedicated simulator token')
        if write and not token:
            raise Stop('Dedicated simulator token required')
        self.port, self.strategy_id, self.write = PORT, STRATEGY_ID, write
        self._token = token
        self._open = opener or build_opener(ProxyHandler({}), NoRedirect()).open

    def _request(self, method, path, body=None, *, scoped=False):
        if scoped and not self._token:
            raise Stop("Dedicated simulator token required")
        headers = {'Content-Type': 'application/json'}
        if scoped:
            headers['X-Strategy-Token'] = self._token
        req = Request(f'http://127.0.0.1:{PORT}{path}',
                      data=None if body is None else json.dumps(body, allow_nan=False).encode(),
                      headers=headers, method=method)
        try:
            try:
                res = self._open(req, timeout=15)
            except HTTPError as exc:
                res = exc
            with res:
                status, data = res.code if isinstance(res, HTTPError) else res.status, res.read()
        except (URLError, OSError, TimeoutError) as exc:
            raise Unknown(f'{method} gateway response unavailable ({type(exc).__name__})') from None
        try:
            result = json.loads(data)
        except (UnicodeError, ValueError):
            raise Unknown(f'{method} gateway response is not JSON') from None
        if not isinstance(result, dict) or status >= 500:
            raise Unknown(f'{method} gateway response not conclusive (HTTP {status})')
        if 200 <= status < 300:
            return result
        detail = result.get('detail')
        reason = detail.get('reason', '') if isinstance(detail, dict) else str(detail or '')
        if status == 409 and method == 'GET' and path.endswith('/' + STRATEGY_ID) and reason in PENDING_REASONS:
            raise Wait('ACCOUNT_RECONCILIATION_PENDING')
        if method == 'POST' and path.endswith(('/orders', '/simulation-replacement')) and status == 409:
            if isinstance(detail, dict) and detail.get('submission_outcome') == 'NOT_SUBMITTED':
                return detail
            if any(reason.startswith(prefix) for prefix in MANUAL_REASONS):
                raise Stop('Gateway requires manual reconciliation or shared registration')
            # A 409 without the same-request proof cannot release the persisted request.
            raise Unknown('Gateway did not prove the request was not submitted')
        raise Stop(f'{method} strategy gateway refused the operation (HTTP {status})')

    def _call(self, method, path='', body=None, *, before_post=None):
        if method != 'GET':
            if not self.write:
                raise Stop('Read-only strategy client')
            try:
                self.require_simulator(writing=True)
            except (Stop, Wait, Unknown) as error:
                if path == '/orders' or path.endswith('/simulation-replacement'):
                    raise NotSent(str(error)) from None
                raise
            if before_post is not None and not before_post():
                raise NotSent('Quote or execution window expired during gateway preflight')
        return self._request(method, f'/api/v1/strategy-accounts/{STRATEGY_ID}{path}', body, scoped=True)

    def status(self):
        overview = self._request('GET', '/api/v1/ops/overview')
        meta = overview.get('meta', {})
        if meta.get('real') is not False or meta.get('port') != PORT:
            raise Stop('Cannot verify 8001 as the simulation gateway')
        health = self._request('GET', '/health')
        strategies = overview.get('strategies')
        registered = None if not isinstance(strategies, list) else any(
            row.get('strategy_id') == STRATEGY_ID for row in strategies if isinstance(row, dict))
        return {
            'port': PORT, 'simulation': True, 'strategy_id': STRATEGY_ID,
            'strategy_registered': registered, 'token_configured': bool(self._token),
            'connected': health.get('connected') is True, 'write_ready': health.get('write_ready') is True,
            'simulation_replacement_enabled': health.get('simulation_order_replacement_enabled') is True,
        }

    def require_simulator(self, *, writing=False):
        status = self.status()
        if not status['connected'] or (writing and not status['write_ready']):
            raise Wait('8001 simulator is disconnected or not ready for the requested operation')
        return status

    def quote(self, code, *, detail=False):
        if code not in ETF_CODES:
            raise Stop('Unexpected ETF code')
        name = 'instrument' if detail else 'tick'
        return self._request('GET', f'/api/v1/{name}?' + urlencode({'stock_code': code}))

    def closing_bar(self, code, day):
        if code not in ETF_CODES:
            raise Stop('Unexpected ETF code')
        query = urlencode({'stock_code': code, 'period': '1d', 'count': -1, 'start_time': day, 'end_time': day,
                           'dividend_type': 'none', 'fill_data': 'false', 'download': 'false', 'subscribe': 'false'})
        rows = self._rows(self._request('GET', '/api/v1/market_data?' + query), 'bars')
        if len(rows) != 1:
            raise Wait('Final unadjusted daily bar is unavailable')
        return rows[0]

    def account(self):
        return Account.parse(self._call('GET'), self.strategy_id)

    def intents(self):
        return self._rows(self._call('GET', '/intents'), 'intents')

    @staticmethod
    def _rows(result, key):
        rows = result.get(key)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise Stop(f'Invalid scoped {key} response')
        return rows

    def events(self, day):
        result = self._call('GET', '/events?' + urlencode({'day': day}))
        if result.get('event_day') != day:
            raise Stop('Gateway did not confirm the requested event day')
        self._rows(result, 'orders')
        self._rows(result, 'trades')
        if 'local_rejections' in result:
            self._rows(result, 'local_rejections')
        return result

    def _order(self, method, intent_id, suffix=''):
        if not identity(intent_id):
            raise Stop('Invalid gateway intent identity')
        return self._call(method, f'/orders/{intent_id}{suffix}')

    def order(self, intent_id):
        return self._order('GET', intent_id)

    def submit(self, request, *, before_post=None):
        return self._call('POST', '/orders', request, before_post=before_post)

    def refresh(self, intent_id):
        return self._order('POST', intent_id, '/refresh')

    def simulation_replace(self, original, request, *, before_post):
        if not identity(original) or request.get('request_id') != f'sim-replace:{original}':
            raise Stop('Expected original simulation replacement identity')
        body = {key: request[key] for key in ('volume', 'limit_price', 'reference_price', 'fee_ceiling')}
        return self._call('POST', f'/orders/{original}/simulation-replacement', body, before_post=before_post)
