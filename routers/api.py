from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from ruamel.yaml import YAML, YAMLError
import asyncio
import uuid
import json
import copy
import io
from typing import Dict, List, Any

# Local imports
from state import state
from schemas import StartRequest, SelectedCheckRequest, UpdateNodeRequest, ExportRequest, RecheckRequest
from core.clash_api import ClashController
from core.ip_checker import check_google_region
from routers.failover import export_target
from utils.exports import save_export
from utils.network import import_url

router = APIRouter(prefix="/api")
yaml = YAML()
yaml.preserve_quotes = True

def _check_status(result: Dict, expected_source: str) -> str:
    if result.get("error") or result.get("pure_score") in (None, "", "❓"):
        return "❌ 失败"
    return "✅" if result.get("source") == expected_source else "⚠️ 降级"


async def _check_node(proxy_url, fast_mode, source, fallback, verify_ping0=False):
    if verify_ping0:
        quality = state.checker.ping0.verify(proxy_url)
    elif fast_mode:
        quality = state.checker.check_fast(proxy_url, source=source, fallback=fallback)
    else:
        quality = state.checker.check_browser(proxy=proxy_url)
    return await asyncio.gather(quality, check_google_region(proxy_url))


# --- Helper Function to run check in background ---
async def _run_check(nodes: List[Dict], config: Dict):
    """Background task: check the selected nodes using Clash API."""
    # Get config values
    api_url = config.get("clash_api_url", "http://127.0.0.1:9097")
    api_secret = config.get("clash_api_secret", "")
    selector = config.get("selector_name", "GLOBAL")
    fast_mode = config.get("fast_mode", True)
    source = config.get("source", "ping0")
    fallback = config.get("fallback", True)
    headless = config.get("headless", True)
    
    # Update checker headless setting dynamically
    state.checker.headless = headless
    
    # Check if empty
    if not nodes:
        state.is_running = False
        state.events.append({"type": "complete", "total": 0})
        return

    state.total = len(nodes)
    
    # Initialize Clash controller
    controller = ClashController(api_url, api_secret)
    
    try:
        # Set Global mode for testing
        await controller.set_mode("global")
        
        # Get proxy port from Clash API
        port = await controller.get_running_port()
        proxy_url = f"http://127.0.0.1:{port}"
        print(f"[Web] Using Clash proxy: {proxy_url}")
        
    except Exception as e:
        state.events.append({
            "type": "error",
            "node_name": "Clash API",
            "error": f"无法连接到 Clash API: {e}"
        })
        state.is_running = False
        state.checker.clear_cache() # Clear cache on error
        state.events.append({"type": "complete", "total": 0})
        return
    
    checked_count = 0
    
    for node in nodes:
        if not state.is_running:
            break

        node_id = node["id"]
        proxy = node["proxy_config"]
        name = node.get("original_name", proxy.get("name", f"Node {node_id}"))
        state.current_node = name
        
        try:
            # 1. Switch to this node via Clash API
            print(f"[Web] Switching to: {name}")
            switched = await controller.switch_proxy(selector, name)
            
            if not switched:
                node_data = {
                    "id": node_id,
                    "original_name": name,
                    "name": f"{name}【❌ 切换失败】",
                    "ip": "❓",
                    "status": "❌ 切换失败",
                    "proxy_config": proxy
                }
                state.nodes = [node_data if existing["id"] == node_id else existing for existing in state.nodes]
                state.events.append({"type": "progress", "progress": checked_count + 1, "total": state.total, "node": node_data})
                checked_count += 1
                state.progress = checked_count
                continue
            
            # 2. Wait for switch to take effect
            await asyncio.sleep(1)
            
            # 3. Check IP through Clash proxy
            result, region = await _check_node(proxy_url, fast_mode, source, fallback)
            
            node_data = {
                "id": node_id,
                "original_name": name,
                "name": f"{name}{result.get('full_string', '')}",
                "ip": result.get("ip", "❓"),
                "google_region": region,
                "risk": result.get("pure_score", "❓"),
                "bot": result.get("bot_score", "N/A"),  # For non-fast mode
                "shared": result.get("shared_users", "N/A"),  # For fast mode
                "type": result.get("ip_attr", "❓"),
                "native": result.get("ip_src", "❓"),
                "source": result.get("source", "unknown"),
                "status": _check_status(result, source if fast_mode else "ippure"),
                "fallback_reason": result.get("fallback_reason"),
                "verification_required": result.get("verification_required", False),
                "error": result.get("error"),
                "proxy_config": proxy
            }
            state.nodes = [node_data if existing["id"] == node_id else existing for existing in state.nodes]
            
            # Push event
            checked_count += 1
            state.events.append({
                "type": "progress",
                "progress": checked_count,
                "total": state.total,
                "node": node_data
            })
            
        except Exception as e:
            node_data = {
                "id": node_id,
                "original_name": name,
                "name": f"{name}【❌ Error】",
                "ip": "❓",
                "status": "❌ 失败",
                "error": str(e),
                "proxy_config": proxy
            }
            state.nodes = [node_data if existing["id"] == node_id else existing for existing in state.nodes]
            checked_count += 1
            state.events.append({
                "type": "progress",
                "progress": checked_count,
                "total": state.total,
                "node": node_data
            })
        
        state.progress = checked_count
    
    # Complete
    state.is_running = False
    state.checker.clear_cache() # Clear cache on completion
    state.events.append({"type": "complete", "total": state.total})


# --- Routes ---

@router.post("/validate")
async def validate_yaml(request: StartRequest):
    """Validate YAML format"""
    try:
        data = yaml.load(request.yaml_content)
        if not data:
            return JSONResponse({"valid": False, "error": "YAML 内容为空"}, status_code=400)
        
        proxies = data.get("proxies", [])
        if not proxies:
            return JSONResponse({"valid": False, "error": "未找到 proxies 节点"}, status_code=400)
        
        return {"valid": True, "node_count": len(proxies)}
    
    except YAMLError as e:
        return JSONResponse({"valid": False, "error": f"YAML 解析错误: {str(e)}"}, status_code=400)


@router.post("/prepare")
async def prepare_nodes(request: StartRequest):
    """Load nodes for selection without switching proxies or checking IPs."""
    if state.is_running or (state.check_task and not state.check_task.done()):
        raise HTTPException(status_code=409, detail="请等待当前检测任务结束")
    try:
        data = yaml.load(request.yaml_content)
    except YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析错误: {str(e)}")
    proxies = data.get("proxies") if isinstance(data, dict) else None
    if not isinstance(proxies, list) or not proxies:
        raise HTTPException(status_code=400, detail="未找到 proxies 节点")
    if any(not isinstance(p, dict) or not isinstance(p.get("name"), str) or not p["name"].strip() for p in proxies):
        raise HTTPException(status_code=400, detail="每个节点必须包含有效名称")
    skip_keywords_str = request.config.get("skip_keywords_str", "")
    if not isinstance(skip_keywords_str, str):
        raise HTTPException(status_code=400, detail="跳过关键词必须为文本")
    skip_keywords = [kw.strip() for kw in skip_keywords_str.split(",") if kw.strip()]
    nodes = [
        {
            "id": index, "original_name": proxy["name"], "name": proxy["name"],
            "ip": "...", "risk": "", "shared": "", "type": "", "native": "",
            "source": "", "status": "pending", "proxy_config": proxy,
        }
        for index, proxy in enumerate(proxies)
        if not any(keyword in proxy["name"] for keyword in skip_keywords)
    ]
    if not nodes:
        raise HTTPException(status_code=400, detail="所有节点均被跳过关键词过滤")
    state.original_yaml = data
    state.nodes = nodes
    state.events = []
    state.progress = 0
    state.total = len(nodes)
    state.current_node = ""
    state.checker.clear_cache()
    return {"nodes": nodes}


@router.post("/start")
async def start_check(request: SelectedCheckRequest):
    """Check only selected nodes from the loaded configuration."""
    if state.is_running or (state.check_task and not state.check_task.done()):
        raise HTTPException(status_code=409, detail="请等待当前检测任务结束")
    try:
        data = yaml.load(request.yaml_content)
    except YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析错误: {str(e)}")
    if not state.nodes or data != state.original_yaml:
        raise HTTPException(status_code=400, detail="配置已改变或尚未加载，请重新加载节点")
    selected_ids = set(request.node_ids)
    if len(selected_ids) != len(request.node_ids) or not selected_ids.issubset({node["id"] for node in state.nodes}):
        raise HTTPException(status_code=400, detail="选中的节点无效或重复，请重新选择")

    state.nodes = [{**node, "status": "pending", "error": None} if node["id"] in selected_ids else node for node in state.nodes]
    selected_nodes = [node for node in state.nodes if node["id"] in selected_ids]
    state.task_id = str(uuid.uuid4())
    state.is_running = True
    state.events = []
    state.progress = 0
    state.total = len(selected_nodes)
    state.current_node = ""
    state.check_task = asyncio.create_task(_run_check(selected_nodes, request.config))
    return {"task_id": state.task_id, "total": state.total}


@router.get("/progress")
async def progress_stream():
    """SSE endpoint for progress updates"""
    async def event_generator():
        last_sent = 0
        while True:
            # Send new events
            while last_sent < len(state.events):
                event = state.events[last_sent]
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                last_sent += 1
            
            # Check if complete
            if not state.is_running and last_sent >= len(state.events):
                break
            
            await asyncio.sleep(0.1)
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
    )


@router.post("/stop")
async def stop_check():
    """Stop running task"""
    if not state.is_running:
        raise HTTPException(status_code=400, detail="没有正在运行的任务")
    
    state.is_running = False
    state.events.append({"type": "stopped"})
    return {"status": "stopped"}


@router.get("/nodes")
async def get_nodes():
    """Get all nodes"""
    return {"nodes": state.nodes, "is_running": state.is_running}


@router.put("/nodes/{node_id}")
async def update_node(node_id: int, request: UpdateNodeRequest):
    """Update node name"""
    for node in state.nodes:
        if node["id"] == node_id:
            node["name"] = request.name
            return {"status": "updated", "node": node}
    
    raise HTTPException(status_code=404, detail="节点不存在")


@router.delete("/nodes/{node_id}")
async def delete_node(node_id: int):
    """Delete node"""
    for i, node in enumerate(state.nodes):
        if node["id"] == node_id:
            state.nodes.pop(i)
            return {"status": "deleted"}
    
    raise HTTPException(status_code=404, detail="节点不存在")


@router.post("/nodes/{node_id}/recheck")
async def recheck_node(node_id: int, request: RecheckRequest):
    """Recheck a specific node"""
    if state.is_running:
        raise HTTPException(status_code=409, detail="请先停止当前的批量检测任务")
    
    # Find the node
    target_node = None
    target_index = -1
    for i, node in enumerate(state.nodes):
        if node["id"] == node_id:
            target_node = node
            target_index = i
            break
    
    if not target_node:
        raise HTTPException(status_code=404, detail="节点不存在")
        
    name = target_node["name"]
    original_name = target_node.get("original_name", name)
    
    # Get config from request
    config = request.config
    if not config:
        print("[Warning] Received EMPTY config for recheck! This usually means frontend app.js is outdated (cached).")

    api_url = config.get("clash_api_url", "http://127.0.0.1:9097")
    api_secret = config.get("clash_api_secret", "")
    selector = config.get("selector_name", "GLOBAL")
    fast_mode = config.get("fast_mode", True)
    source = config.get("source", "ping0")
    fallback = config.get("fallback", True)
    headless = config.get("headless", True)
    if request.verify_ping0 and (
        not fast_mode or source != "ping0" or fallback or not target_node.get("verification_required")
    ):
        raise HTTPException(status_code=400, detail="仅在单独使用 Ping0 且该节点需要验证时可进行人工验证")

    state.checker.headless = headless
    controller = ClashController(api_url, api_secret)
    
    state.is_running = True
    try:
        # 1. Switch
        print(f"[Recheck] Switching to: {original_name}")
        if not await controller.set_mode("global") and request.verify_ping0:
            raise HTTPException(status_code=502, detail="无法切换全局模式，已取消 Ping0 验证")
        switched = await controller.switch_proxy(selector, original_name)
        
        if not switched:
             raise Exception("切换节点失败")
             
        # 2. Wait
        await asyncio.sleep(1)
 
        
        
        # 3. Check
        port = await controller.get_running_port()
        proxy_url = f"http://127.0.0.1:{port}"
        
        # 3. Check IP through Clash proxy
        result, region = await _check_node(proxy_url, fast_mode, source, fallback, request.verify_ping0)
        if request.verify_ping0 and not state.checker._is_usable_result(result):
            raise HTTPException(status_code=502, detail=result.get("error") or "Ping0 验证后数据无效")
        
        # 4. Update Node
        node_data = target_node.copy()
        node_data.update({
            "name": f"{original_name}{result.get('full_string', '')}",
            "ip": result.get("ip", "❓"),
            "google_region": region,
            "risk": result.get("pure_score", "❓"),
            "bot": result.get("bot_score", "N/A"),
            "shared": result.get("shared_users", "N/A"),
            "type": result.get("ip_attr", "❓"),
            "native": result.get("ip_src", "❓"),
            "source": result.get("source", "unknown"),
            "status": _check_status(result, source if fast_mode else "ippure"),
            "fallback_reason": result.get("fallback_reason"),
            "verification_required": result.get("verification_required", False),
            "error": result.get("error"),
        })
        
        if target_index >= len(state.nodes) or state.nodes[target_index] is not target_node:
            raise HTTPException(status_code=409, detail="节点列表已改变，请重新检测")
        state.nodes[target_index] = node_data
        
        # 5. Push Event manually to trigger UI update
        event = {
            "type": "update", # New event type for single update
            "node": node_data
        }
        state.events.append(event)
        
        return {"status": "success", "node": node_data}

    except HTTPException:
        raise
    except Exception as e:
        print(f"[Recheck] Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        state.is_running = False


@router.post("/export")
async def export_yaml(request: ExportRequest, http_request: Request):
    """Export selected nodes as YAML"""
    node_ids = set(request.node_ids)
    selected_nodes = [n for n in state.nodes if n["id"] in node_ids]
    
    if not selected_nodes:
        raise HTTPException(status_code=400, detail="请选择要导出的节点")
    filename, updated_profile = export_target(request.target_profile_id, http_request, "checked")
    
    # Build name mapping for proxy-groups sync
    name_map = {n["original_name"]: n["name"] for n in selected_nodes}
    deleted_names = set(n["original_name"] for n in state.nodes if n["id"] not in node_ids)
    
    # Copy only edited containers; deep-copying YAML rule metadata is expensive.
    export_data = state.original_yaml.copy()
    
    # Replace proxies with updated config and name
    new_proxies = []
    for node in selected_nodes:
        proxy = node["proxy_config"].copy()
        proxy["name"] = node["name"]
        new_proxies.append(proxy)
    
    export_data["proxies"] = new_proxies
    
    # Update proxy-groups
    if "proxy-groups" in export_data:
        export_data["proxy-groups"] = copy.copy(export_data["proxy-groups"])
    for i, original_group in enumerate(export_data.get("proxy-groups", [])):
        group = original_group.copy()
        export_data["proxy-groups"][i] = group
        new_group_proxies = []
        for proxy_name in group.get("proxies", []):
            if proxy_name in deleted_names:
                continue  # Skip deleted nodes
            if proxy_name in name_map:
                new_group_proxies.append(name_map[proxy_name])
            else:
                new_group_proxies.append(proxy_name)  # Keep DIRECT, REJECT, etc.
        group["proxies"] = new_group_proxies
    
    # Generate YAML
    stream = io.StringIO()
    yaml.dump(export_data, stream)
    yaml_content = stream.getvalue()
    
    # Save to file system for URL access
    filename = filename or f"clash_checked_{uuid.uuid4().hex}.yaml"
    save_export("exports", filename, yaml_content)

    return {
        "yaml": yaml_content,
        "filename": filename,
        "url": f"/exports/{filename}",
        "import_url": import_url(http_request, f"/exports/{filename}"),
        "export_kind": "checked",
        "updated_profile": updated_profile,
        "updated_profile_id": request.target_profile_id if updated_profile else None,
    }
