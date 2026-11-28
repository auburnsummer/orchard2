import httpx
from huey.contrib.djhuey import task
from orchard.settings import DISCORD_BOT_TOKEN


@task()
def react_to_message(channel_id: str, message_id: str, emoji: str):
    with httpx.Client() as client:
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me"
        client.put(url, headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"})
