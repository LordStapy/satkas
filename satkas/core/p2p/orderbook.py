import asyncio
from dataclasses import dataclass

# Bid is kas2X, ask is X2kas. `both` merges the two rails into one price.
_BIDS = {
    'off-chain': ('kas2sat',),
    'on-chain': ('kas2btc',),
    'both': ('kas2sat', 'kas2btc'),
}
_ASKS = {
    'off-chain': ('sat2kas',),
    'on-chain': ('btc2kas',),
    'both': ('sat2kas', 'btc2kas'),
}
SIDES = ('sat2kas', 'kas2sat', 'btc2kas', 'kas2btc')


@dataclass(frozen=True)
class Offer:
    pubkey: str
    swap_endpoint: str | None
    swap_type: str
    p2p_price: int
    min_amount: int
    max_amount: int


@dataclass(frozen=True)
class Level:
    swap_type: str
    p2p_price: int
    min_amount: int
    max_amount: int
    count: int


class Orderbook:
    def __init__(self):
        self._rows = {}

    def replace_maker(self, pubkey, swap_endpoint, books):
        """Replace this maker's rows with one snapshot. Missing sides are cleared."""
        self.drop_maker(pubkey)
        if not isinstance(books, dict):
            return
        for side in SIDES:
            for raw in books.get(side) or []:
                offer = _offer(pubkey, swap_endpoint, side, raw)
                if offer is not None:
                    self._rows[(pubkey, side, offer.p2p_price)] = offer

    def drop_maker(self, pubkey):
        for key in [key for key in self._rows if key[0] == pubkey]:
            del self._rows[key]

    def levels(self, rail='off-chain'):
        return (
            _levels(self._rows.values(), _BIDS[rail], high_first=True),
            _levels(self._rows.values(), _ASKS[rail], high_first=False),
        )

    def makers_at(self, swap_type, p2p_price):
        return [
            offer for offer in self._rows.values()
            if offer.swap_type == swap_type and offer.p2p_price == p2p_price
        ]

    def offers_of(self, pubkey):
        return [offer for offer in self._rows.values() if offer.pubkey == pubkey]

    async def quote_level(self, swap_type, p2p_price, quote, timeout=10):
        """Yield (pubkey, (base_rate, min, max)) for makers that answer.

        quote(endpoint) returns ((base_rate, min, max), valid_until) or False.
        A missing endpoint, a timeout, or a bad answer is skipped.
        """
        offers = [
            offer for offer in self.makers_at(swap_type, p2p_price)
            if offer.swap_endpoint
        ]

        async def one(offer):
            try:
                result = await asyncio.wait_for(quote(offer.swap_endpoint), timeout)
            except Exception:
                return None
            price = result[0] if isinstance(result, tuple) and result else None
            if not isinstance(price, (tuple, list)) or len(price) < 3:
                return None
            try:
                return offer.pubkey, (float(price[0]), int(price[1]), int(price[2]))
            except (TypeError, ValueError):
                return None

        tasks = [asyncio.create_task(one(offer)) for offer in offers]
        try:
            for done in asyncio.as_completed(tasks):
                got = await done
                if got:
                    yield got
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _offer(pubkey, swap_endpoint, side, raw):
    if not isinstance(raw, dict):
        return None
    try:
        return Offer(
            pubkey,
            swap_endpoint or None,
            side,
            int(raw['price']),
            int(raw['min_amount']),
            int(raw['max_amount']),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _levels(offers, sides, high_first):
    buckets = {}
    for offer in offers:
        if offer.swap_type not in sides:
            continue
        buckets.setdefault(offer.p2p_price, []).append(offer)
    levels = []
    for price, group in buckets.items():
        types = {item.swap_type for item in group}
        levels.append(Level(
            types.pop() if len(types) == 1 else '',
            price,
            min(item.min_amount for item in group),
            max(item.max_amount for item in group),
            len(group),
        ))
    levels.sort(key=lambda lv: -lv.p2p_price if high_first else lv.p2p_price)
    return levels
