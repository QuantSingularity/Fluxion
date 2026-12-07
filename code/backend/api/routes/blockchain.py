"""On-chain endpoints backed by the Fluxion protocol contracts."""

from typing import Any, Dict, List, Literal, Optional, Union

from api.routes.auth import get_current_user
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from services.blockchain import (
    PREPARE_ACTIONS,
    BlockchainError,
    BlockchainService,
    get_blockchain_service,
)

router = APIRouter(prefix="/blockchain")

# Roles allowed to trigger transactions signed by the backend's operator key.
OPERATOR_ROLES = {"admin", "super_admin", "risk_manager"}

ASSET_ID = Path(..., min_length=1, max_length=66, description="Symbol or bytes32 hex")
POOL_ID = Path(..., min_length=66, max_length=66, description="bytes32 hex pool id")
ADDRESS = Path(..., min_length=42, max_length=42, description="0x-prefixed address")
TX_HASH = Path(..., min_length=66, max_length=66, description="0x-prefixed tx hash")

Amount = Union[str, int, float]


def _service() -> BlockchainService:
    return get_blockchain_service()


def _http(exc: BlockchainError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


async def _respond(call: Any) -> Dict[str, Any]:
    try:
        return {"success": True, "data": await call}
    except BlockchainError as exc:
        raise _http(exc)


def require_operator(
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    roles = current_user.get("roles") or []
    if isinstance(roles, str):
        roles = [roles]
    if not OPERATOR_ROLES.intersection(roles):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return current_user


class LiquidateRequest(BaseModel):
    asset_id: str = Field(..., min_length=1, max_length=66)
    user: str = Field(..., min_length=42, max_length=42)
    debt_repaid: Amount = Field(..., description="Synthetic debt to repay, in tokens")


class AuctionRequest(BaseModel):
    asset_id: str = Field(..., min_length=1, max_length=66)
    user: str = Field(..., min_length=42, max_length=42)


class PrepareRequest(BaseModel):
    action: Literal[PREPARE_ACTIONS]
    sender: str = Field(..., min_length=42, max_length=42)
    asset_id: Optional[str] = Field(default=None, max_length=66)
    pool_id: Optional[str] = Field(default=None, max_length=66)
    collateral_amount: Optional[Amount] = None
    mint_amount: Optional[Amount] = None
    amount: Optional[Amount] = None
    amounts: Optional[List[Amount]] = Field(default=None, max_length=16)
    percentage: Optional[int] = Field(default=None, ge=1, le=100)
    lock_period: Optional[int] = Field(default=None, ge=0)


# ------------------------------------------------------------------- status


@router.get("/status", summary="Chain connection, signer, and contract status")
async def blockchain_status():
    return await _respond(_service().status())


@router.get("/contracts", summary="Configured protocol contracts")
async def blockchain_contracts():
    try:
        return {"success": True, "data": _service().contracts_info()}
    except BlockchainError as exc:
        raise _http(exc)


# ---------------------------------------------------------- synthetic assets


@router.get("/synthetics", summary="Synthetic assets registered on chain")
async def list_synthetics(
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
):
    return await _respond(_service().list_synthetics(limit, offset))


@router.get("/synthetics/{asset_id}", summary="One synthetic asset")
async def get_synthetic(asset_id: str = ASSET_ID):
    return await _respond(_service().get_synthetic(asset_id))


@router.get(
    "/synthetics/{asset_id}/positions/{address}",
    summary="A user's collateralised position in a synthetic asset",
)
async def get_position(asset_id: str = ASSET_ID, address: str = ADDRESS):
    return await _respond(_service().get_position(asset_id, address))


# --------------------------------------------------------------------- pools


@router.get("/pools", summary="Liquidity pools created on chain")
async def list_pools(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    from_block: Optional[int] = Query(None, ge=0),
):
    return await _respond(_service().list_pools(limit, offset, from_block))


@router.get("/pools/{pool_id}", summary="One liquidity pool")
async def get_pool(pool_id: str = POOL_ID):
    return await _respond(_service().get_pool(pool_id))


@router.get(
    "/pools/{pool_id}/liquidity/{address}",
    summary="A provider's liquidity in a pool",
)
async def get_user_liquidity(pool_id: str = POOL_ID, address: str = ADDRESS):
    return await _respond(_service().get_user_liquidity(pool_id, address))


@router.get("/users/{address}/pools", summary="Pools a user has provided liquidity to")
async def get_user_pools(address: str = ADDRESS):
    return await _respond(_service().get_user_pools(address))


# -------------------------------------------------------------- liquidations


@router.get("/liquidation/status", summary="Liquidation engine state and parameters")
async def liquidation_status():
    return await _respond(_service().liquidation_status())


@router.get(
    "/liquidation/liquidators/{address}", summary="Keeper statistics for an address"
)
async def liquidator_stats(address: str = ADDRESS):
    return await _respond(_service().get_liquidator_stats(address))


@router.get(
    "/liquidation/auctions/{asset_id}/{address}",
    summary="Dutch-auction state of a position",
)
async def get_auction(asset_id: str = ASSET_ID, address: str = ADDRESS):
    return await _respond(_service().get_auction(asset_id, address))


# ---------------------------------------------------------------- governance


@router.get("/governance-token", summary="Governance token parameters and totals")
async def governance_token():
    return await _respond(_service().token_info())


@router.get(
    "/governance-token/{address}",
    summary="Governance token balance, voting power, and staking for an address",
)
async def governance_token_account(address: str = ADDRESS):
    return await _respond(_service().token_account(address))


# ------------------------------------------------------------------- events


@router.get("/events", summary="Recent contract events, newest first")
async def get_events(
    contract: str = Query(..., description="factory, pools, liquidation, or token"),
    event: str = Query(..., description="Event name, for example Minted"),
    from_block: Optional[int] = Query(None, ge=0),
    to_block: Optional[int] = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    return await _respond(
        _service().get_events(contract, event, from_block, to_block, limit)
    )


@router.get("/transactions/{tx_hash}", summary="Receipt and decoded protocol events")
async def get_transaction(tx_hash: str = TX_HASH):
    return await _respond(_service().get_transaction(tx_hash))


# ------------------------------------------------- unsigned transactions


@router.post(
    "/transactions/prepare",
    summary="Build an unsigned transaction for the user's wallet to sign",
)
async def prepare_transaction(
    request: PrepareRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    params = request.model_dump(exclude={"action", "sender"}, exclude_none=True)
    return await _respond(
        _service().prepare_transaction(request.action, request.sender, params)
    )


# ---------------------------------------------------- operator (signed) writes


@router.post(
    "/synthetics/{asset_id}/refresh-price",
    summary="Pull the latest oracle price into the factory (operator)",
)
async def refresh_price(
    asset_id: str = ASSET_ID, operator: Dict[str, Any] = Depends(require_operator)
):
    return await _respond(_service().refresh_price(asset_id))


@router.post("/liquidation/liquidate", summary="Liquidate a position (operator)")
async def liquidate(
    request: LiquidateRequest, operator: Dict[str, Any] = Depends(require_operator)
):
    return await _respond(
        _service().liquidate(request.asset_id, request.user, str(request.debt_repaid))
    )


@router.post("/liquidation/auctions", summary="Start a liquidation auction (operator)")
async def start_auction(
    request: AuctionRequest, operator: Dict[str, Any] = Depends(require_operator)
):
    return await _respond(_service().start_auction(request.asset_id, request.user))


@router.post("/liquidation/pause", summary="Pause liquidations (operator)")
async def pause_liquidations(operator: Dict[str, Any] = Depends(require_operator)):
    return await _respond(_service().set_liquidations_paused(True))


@router.post("/liquidation/resume", summary="Resume liquidations (operator)")
async def resume_liquidations(operator: Dict[str, Any] = Depends(require_operator)):
    return await _respond(_service().set_liquidations_paused(False))


@router.post("/pools/{pool_id}/activate", summary="Activate a pool (operator)")
async def activate_pool(
    pool_id: str = POOL_ID, operator: Dict[str, Any] = Depends(require_operator)
):
    return await _respond(_service().set_pool_active(pool_id, True))


@router.post("/pools/{pool_id}/deactivate", summary="Deactivate a pool (operator)")
async def deactivate_pool(
    pool_id: str = POOL_ID, operator: Dict[str, Any] = Depends(require_operator)
):
    return await _respond(_service().set_pool_active(pool_id, False))
