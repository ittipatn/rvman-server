import asyncio
import json
import uuid
import websockets
import time
import random
import os

players = {}
bombs = {}
explosions = []

# grid: 0 = empty, 1 = indestructible, 2 = breakable, 3 = item_bomb, 4 = item_radius, 5 = item_speed
grid = []
WIDTH = 23
HEIGHT = 17

# Safe spawn positions for up to 10 players (corners and edges, always clear)
SPAWN_POINTS = [
    (0,0),  (0,2),  (2,0),
    (WIDTH-1, 0), (WIDTH-3, 0), (WIDTH-1, 2),
    (0, HEIGHT-1), (0, HEIGHT-3), (2, HEIGHT-1),
    (WIDTH-1, HEIGHT-1)
]

def generate_map():
    global grid
    grid = [[0 for _ in range(HEIGHT)] for _ in range(WIDTH)]
    for x in range(WIDTH):
        for y in range(HEIGHT):
            if x % 2 == 1 and y % 2 == 1:
                grid[x][y] = 1  # Indestructible
            elif (x + y) % 3 == 0:
                # Keep spawn zones clear (2x2 around each spawn point)
                safe = False
                for sx, sy in SPAWN_POINTS:
                    if abs(x - sx) <= 1 and abs(y - sy) <= 1:
                        safe = True
                        break
                if not safe:
                    grid[x][y] = 2  # Breakable

generate_map()

async def broadcast(message):
    if players:
        websockets.broadcast([p["websocket"] for p in players.values()], message)

async def handle_bomb_explosion(bomb_id):
    if bomb_id not in bombs: return
    bomb = bombs[bomb_id]
    bx = bomb['x']
    by = bomb['y']
    radius = bomb['radius']
    owner_id = bomb['owner']
    
    if owner_id in players:
        players[owner_id]['currentBombs'] -= 1

    del bombs[bomb_id]

    explosion_cells = [(bx, by)]
    
    # Calculate blast in 4 directions
    directions = [(1,0), (-1,0), (0,1), (0,-1)]
    for dx, dy in directions:
        for r in range(1, radius + 1):
            nx, ny = bx + dx * r, by + dy * r
            if nx < 0 or nx >= WIDTH or ny < 0 or ny >= HEIGHT: break
            
            if grid[nx][ny] == 1:
                break # Indestructible
            elif grid[nx][ny] == 2:
                # Breakable wall hit
                grid[nx][ny] = 0
                explosion_cells.append((nx, ny))
                # Chance to drop item
                rand = random.random()
                if rand < 0.15: grid[nx][ny] = 3 # Bomb up
                elif rand < 0.30: grid[nx][ny] = 4 # Radius up
                elif rand < 0.40: grid[nx][ny] = 5 # Speed up
                break
            elif grid[nx][ny] in [3, 4, 5]:
                # Destroy item
                grid[nx][ny] = 0
                explosion_cells.append((nx, ny))
            else:
                # Empty space
                explosion_cells.append((nx, ny))
                # Check if hit another bomb
                for other_bomb_id, other_bomb in list(bombs.items()):
                    if other_bomb['x'] == nx and other_bomb['y'] == ny:
                        # Chain explosion
                        asyncio.create_task(handle_bomb_explosion(other_bomb_id))

    # Check player deaths
    for p_id, p in players.items():
        if p['alive'] and (p['x'], p['y']) in explosion_cells:
            p['alive'] = False
            await broadcast(json.dumps({
                "type": "player_died",
                "id": p_id
            }))

    await broadcast(json.dumps({
        "type": "explosion",
        "cells": explosion_cells,
        "grid": grid
    }))

    # We don't remove explosion cells from screen immediately, client will render it shortly
    # Just broadcasting the event is enough

async def handler(websocket):
    if len(players) >= 10:
        await websocket.close()
        return

    player_id = str(uuid.uuid4())
    # Assign spawn point
    spawn_index = len(players) % len(SPAWN_POINTS)
    sx, sy = SPAWN_POINTS[spawn_index]

    players[player_id] = {
        "websocket": websocket,
        "id": player_id,
        "x": sx, "y": sy,
        "name": "Player",
        "color": "#ff0000",
        "emoji": "😀",
        "faceUrl": "",
        "alive": True,
        "maxBombs": 1,
        "currentBombs": 0,
        "radius": 1,
        "speed": 1
    }
    
    try:
        await websocket.send(json.dumps({
            "type": "init",
            "id": player_id,
            "grid": grid,
            "players": {pid: {k: v for k, v in p.items() if k != "websocket"} for pid, p in players.items()},
            "bombs": bombs
        }))
        
        await broadcast(json.dumps({
            "type": "player_joined",
            "player": {k: v for k, v in players[player_id].items() if k != "websocket"}
        }))
        
        async for message in websocket:
            data = json.loads(message)
            p = players[player_id]
            
            if data["type"] == "update_profile":
                p["name"] = data.get("name", "Player")
                p["color"] = data.get("color", "#ff0000")
                p["faceUrl"] = data.get("faceUrl", "")
                p["emoji"] = data.get("emoji", "😀")
                await broadcast(json.dumps({
                    "type": "player_updated",
                    "player": {k: v for k, v in p.items() if k != "websocket"}
                }))
                
            elif data["type"] == "move":
                if p["alive"]:
                    nx, ny = data["x"], data["y"]
                    # Basic server-side check
                    if 0 <= nx < WIDTH and 0 <= ny < HEIGHT and grid[nx][ny] not in [1, 2]:
                        # Check collision with bombs
                        hit_bomb = any(b['x'] == nx and b['y'] == ny for b in bombs.values())
                        if not hit_bomb:
                            p["x"] = nx
                            p["y"] = ny
                            
                            # Check item pickup
                            if grid[nx][ny] in [3, 4, 5]:
                                item_type = grid[nx][ny]
                                grid[nx][ny] = 0
                                if item_type == 3: p['maxBombs'] += 1
                                elif item_type == 4: p['radius'] += 1
                                elif item_type == 5: p['speed'] += 1
                                
                                await broadcast(json.dumps({"type": "grid_update", "grid": grid}))
                                await broadcast(json.dumps({"type": "player_stats", "id": player_id, "stats": {"maxBombs": p['maxBombs'], "radius": p['radius'], "speed": p['speed']}}))

                            await broadcast(json.dumps({
                                "type": "player_moved",
                                "id": player_id,
                                "x": nx,
                                "y": ny
                            }))
                            
            elif data["type"] == "place_bomb":
                if p["alive"] and p["currentBombs"] < p["maxBombs"]:
                    bx, by = p["x"], p["y"]
                    # Don't place if already a bomb there
                    if not any(b['x'] == bx and b['y'] == by for b in bombs.values()):
                        bomb_id = str(uuid.uuid4())
                        bombs[bomb_id] = {
                            "id": bomb_id,
                            "x": bx, "y": by,
                            "radius": p["radius"],
                            "owner": player_id
                        }
                        p["currentBombs"] += 1
                        
                        await broadcast(json.dumps({
                            "type": "bomb_placed",
                            "bomb": bombs[bomb_id]
                        }))
                        
                        # Schedule explosion
                        async def explode_later(b_id):
                            await asyncio.sleep(3)
                            await handle_bomb_explosion(b_id)
                        
                        asyncio.create_task(explode_later(bomb_id))
                        
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        del players[player_id]
        await broadcast(json.dumps({
            "type": "player_left",
            "id": player_id
        }))

async def main():
    port = int(os.environ.get("PORT", 8080))
    async with websockets.serve(handler, "0.0.0.0", port):
        print(f"RVman Server running on ws://0.0.0.0:{port}")
        await asyncio.Future()

if __name__ == "__main__":
    asyncio.run(main())
