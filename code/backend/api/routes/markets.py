"""
Market data routes for Fluxion Backend.

Exposes read endpoints for liquidity pools, synthetic assets, and tradable
assets. These power the web and mobile frontends (pools/synthetics/assets
screens). The underlying domain models already exist in models/blockchain.py
(LiquidityPool, SyntheticAsset); these routes provide the HTTP surface the
frontends were written against.

The handlers return representative data from an in-memory snapshot so the
integrated stack works end to end without a populated database. Swap
``_POOLS`` / ``_SYNTHETICS`` for real queries against the LiquidityPool /
SyntheticAsset tables when the persistence layer is wired up.

Every route also accepts ``source=onchain`` to serve live data read from the
deployed protocol contracts (see services.blockchain) in the same envelope.
"""

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from services.blockchain import BlockchainError, get_blockchain_service
from services.market.market_data import POOLS, SYNTHETICS

router = APIRouter()


_POOLS = POOLS
_SYNTHETICS = SYNTHETICS

# Largest page the on-chain service returns in one call.
ONCHAIN_PAGE_MAX = 200

SOURCE_QUERY = Query(
    default="simulated",
    description="simulated (in-memory snapshot) or onchain (deployed contracts)",
)


def _paginate(
    items: List[Dict[str, Any]], limit: int, offset: int
) -> List[Dict[str, Any]]:
    return items[offset : offset + limit]


def _search(items: List[Dict[str, Any]], q: Optional[str]) -> List[Dict[str, Any]]:
    if not q:
        return items
    ql = q.lower()
    return [
        i
        for i in items
        if ql in str(i.get("name", "")).lower()
        or ql in str(i.get("symbol", "")).lower()
        or ql in str(i.get("pair", "")).lower()
        or ql in str(i.get("id", "")).lower()
    ]


def _http(exc: BlockchainError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


def _number(value: Optional[str]) -> Optional[float]:
    return None if value is None else float(value)


def _synthetic_view(item: Dict[str, Any], min_ratio: Optional[float]) -> Dict[str, Any]:
    oracle = item.get("oracle")
    price = oracle["price"] if oracle else item["cached_price"]
    label = item["symbol"] or item["asset_id"]
    return {
        "id": item["asset_id"],
        "symbol": label,
        "name": item["synthetic_token"]["name"] or label,
        "price": _number(price),
        "total_supply": _number(item["total_minted"]),
        "collateral_symbol": item["collateral_token"]["symbol"],
        "min_collateral_ratio": min_ratio,
        "active": item["active"],
        "oracle_stale": None if oracle is None else oracle["stale"],
        "token_address": item["synthetic_token"]["address"],
        "source": "onchain",
    }


def _pool_view(item: Dict[str, Any]) -> Dict[str, Any]:
    symbols = [a["symbol"] or a["address"] for a in item["assets"]]
    return {
        "id": item["pool_id"],
        "name": "/".join(symbols),
        "pair": "/".join(symbols),
        "assets": symbols,
        "weights": [_number(a["weight_percent"]) for a in item["assets"]],
        "fee_percent": _number(item["fee_percent"]),
        "total_liquidity": _number(item["total_liquidity"]),
        "amplification": item["amplification"],
        "active": item["active"],
        "source": "onchain",
    }


async def _onchain_synthetics(
    limit: int, offset: int, search: Optional[str]
) -> Dict[str, Any]:
    try:
        if search:
            data = await get_blockchain_service().list_synthetics(ONCHAIN_PAGE_MAX, 0)
        else:
            data = await get_blockchain_service().list_synthetics(
                min(limit, ONCHAIN_PAGE_MAX), offset
            )
    except BlockchainError as exc:
        raise _http(exc)
    ratio = data["parameters"]["min_collateral_ratio_bps"] / 100
    items = [_synthetic_view(i, ratio) for i in data["items"]]
    total = data["total"]
    if search:
        items = _search(items, search)
        total = len(items)
        items = _paginate(items, limit, offset)
    return {"success": True, "data": items, "total": total, "source": "onchain"}


async def _onchain_synthetic(asset_id: str) -> Dict[str, Any]:
    try:
        item = await get_blockchain_service().get_synthetic(asset_id)
    except BlockchainError as exc:
        raise _http(exc)
    ratio = item["parameters"]["min_collateral_ratio_bps"] / 100
    return {"success": True, "data": _synthetic_view(item, ratio), "source": "onchain"}


async def _onchain_pools(
    limit: int, offset: int, search: Optional[str]
) -> Dict[str, Any]:
    try:
        if search:
            data = await get_blockchain_service().list_pools(ONCHAIN_PAGE_MAX, 0)
        else:
            data = await get_blockchain_service().list_pools(
                min(limit, ONCHAIN_PAGE_MAX), offset
            )
    except BlockchainError as exc:
        raise _http(exc)
    items = [_pool_view(i) for i in data["items"]]
    total = data["total"]
    if search:
        items = _search(items, search)
        total = len(items)
        items = _paginate(items, limit, offset)
    return {"success": True, "data": items, "total": total, "source": "onchain"}


async def _onchain_pool(pool_id: str) -> Dict[str, Any]:
    try:
        item = await get_blockchain_service().get_pool(pool_id)
    except BlockchainError as exc:
        raise _http(exc)
    return {"success": True, "data": _pool_view(item), "source": "onchain"}


# -- Pools --


@router.get("/pools", summary="List liquidity pools")
async def list_pools(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: Optional[str] = Query(default=None),
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    if source == "onchain":
        return await _onchain_pools(limit, offset, search)
    pools = _search(_POOLS, search)
    return {
        "success": True,
        "data": _paginate(pools, limit, offset),
        "total": len(pools),
    }


@router.get("/pools/{pool_id}", summary="Get a pool by ID")
async def get_pool(
    pool_id: str,
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    if source == "onchain":
        return await _onchain_pool(pool_id)
    for p in _POOLS:
        if p["id"] == pool_id:
            return {"success": True, "data": p}
    raise HTTPException(status_code=404, detail="Pool not found")


# -- Synthetic assets --


@router.get("/synthetics", summary="List synthetic assets")
async def list_synthetics(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: Optional[str] = Query(default=None),
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    if source == "onchain":
        return await _onchain_synthetics(limit, offset, search)
    synths = _search(_SYNTHETICS, search)
    return {
        "success": True,
        "data": _paginate(synths, limit, offset),
        "total": len(synths),
    }


@router.get("/synthetics/{asset_id}", summary="Get a synthetic asset by ID")
async def get_synthetic(
    asset_id: str,
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    if source == "onchain":
        return await _onchain_synthetic(asset_id)
    for s in _SYNTHETICS:
        if s["id"] == asset_id or s["symbol"].lower() == asset_id.lower():
            return {"success": True, "data": s}
    raise HTTPException(status_code=404, detail="Synthetic asset not found")


# -- Assets (alias used by the mobile app) --


@router.get("/assets", summary="List tradable assets")
async def list_assets(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: Optional[str] = Query(default=None),
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    # Mobile's Assets screen consumes the synthetic-asset catalogue.
    if source == "onchain":
        return await _onchain_synthetics(limit, offset, search)
    assets = _search(_SYNTHETICS, search)
    return {
        "success": True,
        "data": _paginate(assets, limit, offset),
        "total": len(assets),
    }


@router.get("/assets/{asset_id}", summary="Get an asset by ID")
async def get_asset(
    asset_id: str,
    source: Literal["simulated", "onchain"] = SOURCE_QUERY,
):
    if source == "onchain":
        return await _onchain_synthetic(asset_id)
    for s in _SYNTHETICS:
        if s["id"] == asset_id or s["symbol"].lower() == asset_id.lower():
            return {"success": True, "data": s}
    raise HTTPException(status_code=404, detail="Asset not found")
