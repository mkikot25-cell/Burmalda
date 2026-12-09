async def main():
    port = int(os.environ.get("PORT", 7860))
    print(f"BlockTube Server running on 0.0.0.0:{port}")
    async with websockets.serve(
        handler,
        "0.0.0.0",
        port,
        process_request=health_check,
        max_size=2**22
    ):
        await asyncio.Future()
