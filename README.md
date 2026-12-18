## 🔄 SatKas - a BTC-KAS Atomic Swap Platform

### *Bridging Bitcoin and Kaspa Without Boundaries*

---

### Getting Started:

**Requirements:** 

- `tor` is required 
- any LN wallet for receiving sats. **For sending payments, make sure the wallet displays the payment preimage**.
- any Kaspa / Bitcoin wallet can be used. One-click payments are available for go-kaspawallet and bitcoind users.



**Install:**

Note: kivymd has a dependency on the [cairo graphics library](https://cairographics.org/), SatKas doesn't use widgets requiring cairo rendering and we can bypass it with the following commands:

```
# It's recommended to use a virtual environment
python3 -m venv venv
source venv/bin/activate
# Install kivymd without dependencies
pip3 install kivymd==2.0.0 --no-deps
pip3 install satkas
# The error complaining about the missing materialshapes is expected, it's the cairo one we bypassed
```

If you have cairo installed, you can directly run:

```
pip3 install 'satkas[kivymd]'
```



#### Start the UI app:

```
satkas
```

**SatKas is experimental software, test it with small amounts of KAS and sats!**

Missing / limitations:

- Example scripts were not updated, they are most likely broken.
- UI is Taker only, Maker interface TBD.
- DB is NOT encrypted, all configs (including passwords) are stored in plaintext.

Swaps work in **both directions**, users can exchange:

- Bitcoin (on-chain or LN) ---> KAS 
- KAS ---> Bitcoin (on-chain or LN)

---

### p2p-offers network

SatKas makers and takers are compatible with [p2p-offers](https://github.com/thesheepcat/p2p-offers), a peer-to-peer network for maker offers. They can use it instead of the SatKas P2P network: SatKas talks only to a p2p-offers daemon on the same machine, and the daemon joins the network. The maker signs its offers with its SatKas node key, so the key never leaves SatKas.

The two networks are separate: a taker on p2p-offers only sees makers publishing on p2p-offers. SatKas P2P stays the default.

**Requirements:** a p2p-offers daemon running on the same machine, as the same user, in Tor mode (SatKas makers are reached at `.onion` addresses). See the [p2p-offers README](https://github.com/thesheepcat/p2p-offers) to set it up.

**Configuration** (environment variables, for both maker and taker):

| Variable | Value |
|---|---|
| `P2P_NETWORK` | `offers` to use p2p-offers, `satkas` (default) for SatKas P2P |
| `P2P_OFFERS_DATA_DIR` | The daemon's `data_dir`, default `~/.p2p-offers`. SatKas connects to `node.sock` and reads the access cookie from `.cookie` in this folder |
| `P2P_OFFERS_SOCKET` | Optional: the daemon's API socket, if it is not `<data_dir>/node.sock` |

**Taker:**

```
P2P_NETWORK=offers satkas
```

The same applies to `satkas --server`. Makers appear in the order book and in the peer list once their offers reach the daemon: within 60–90 seconds after the daemon starts. Swaps still go through Tor: the taker contacts the maker's `.onion` directly.

**Maker:**

```
P2P_NETWORK=offers python examples/maker_example.py
```

If you start your maker from your own script (for example, an adapted copy of `examples/maker_example.py`), use `OffersMakerNode` instead of `MakerNode`:

```python
from satkas.core.p2p.offers_maker_node import OffersMakerNode

p2p_maker = OffersMakerNode(loop, maker)
loop.run_until_complete(p2p_maker.start())
```

The maker publishes its offers when it starts, as soon as prices change, and every 60 seconds, and withdraws them when it stops. Its swap endpoint is its own `.onion` (Tor control port needed, as for any SatKas maker). If the daemon has no peers yet, publishing is retried every 10 seconds.

---

For feedback and suggestions: tag me in Kaspa Official Discord server or drop a message on Telegram (@LordStapy)