def build(platform, settings, state_dir):
    """Return (broker, market_data) for a platform such as zerodha, zerodha-2 or angelone.
    In paper mode orders are simulated; prices still come from the broker."""
    broker = settings.broker or platform.partition("-")[0]
    if broker == "coindcx":
        from .coindcx import CoinDCX
        live = CoinDCX(settings)
    elif broker == "zerodha":
        from .zerodha import Zerodha
        live = Zerodha(settings, state_dir)
    elif broker == "angelone":
        from .angelone import AngelOne
        live = AngelOne(settings, state_dir)
    else:
        raise ValueError(f"unknown platform {platform!r}")

    if settings.mode == "live":
        return live, live
    from .paper import PaperBroker
    return PaperBroker(platform, live, state_dir, settings.paper_cash), live
