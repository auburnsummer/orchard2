import asyncio
import traceback
from io import BufferedRandom, BytesIO
from tempfile import TemporaryFile
from typing import NamedTuple

import httpx
import msgspec
import sentry_sdk
from aiohttp import ClientSession
from aiohttp_s3_client import S3Client
from asgiref.sync import async_to_sync
from django.db import IntegrityError, transaction
from cafe.tasks.react_to_message import react_to_message
from essfree.essfree import Essfree
from huey.contrib.djhuey import db_task
from orchard.settings import (
    DISCORD_BOT_TOKEN,
    DISCORD_CLIENT_ID,
    S3_ACCESS_KEY_ID,
    S3_API_URL,
    S3_PUBLIC_CDN_URL,
    S3_REGION,
    S3_SECRET_ACCESS_KEY,
)
from vitals import vitals, vitals_quick
from vitals.msgspec_schema import VitalsLevel, VitalsLevelImmutable

from cafe.models.add_session import AddSession, AddSessionPhase
from cafe.models.rdlevels.prefill import RDLevelPrefillResult
from cafe.models.rdlevels.rdlevel import RDLevel


class UploadFilesURLs(NamedTuple):
    rdzip_url: str
    image_url: str
    icon_url: str | None
    thumb_url: str

def make_level_from_prefill(prefill: RDLevelPrefillResult, overrides: dict = {}) -> RDLevel:
    args = {
        **prefill.data,
        **overrides,
        "prefill_version": prefill.version,
        "approval": 0,
        "submitter": prefill.user,
        "club": prefill.club
    }
    if args['icon_url'] is None:
        args['icon_url'] = ''
    level = RDLevel(**args)
    return level


@async_to_sync
async def upload_files(level: VitalsLevel | VitalsLevelImmutable, f: BufferedRandom):
    async with ClientSession(raise_for_status=True) as session:
        client = S3Client(
            url=S3_API_URL,
            session=session,
            access_key_id=S3_ACCESS_KEY_ID,
            secret_access_key=S3_SECRET_ACCESS_KEY,
            region=S3_REGION
        )
        esfree = Essfree(client, S3_PUBLIC_CDN_URL)

        async with asyncio.TaskGroup() as tg:
            rdzip_task = tg.create_task(esfree.upload_file(f, "rdzips", ".rdzip"))
            image_task = tg.create_task(esfree.upload_file(BytesIO(level.image), "images", ".png"))
            icon_task = tg.create_task(esfree.upload_file(BytesIO(level.icon), "icons", ".png")) if level.icon else None
            thumb_task = tg.create_task(esfree.upload_file(BytesIO(level.thumb), "thumbs", ".webp"))

        rdzip_url = rdzip_task.result()
        image_url = image_task.result()
        icon_url = icon_task.result() if icon_task else None
        thumb_url = thumb_task.result()
        return UploadFilesURLs(
            rdzip_url,
            image_url,
            icon_url,
            thumb_url
        )

@db_task(priority=200)
def run_prefill_v2(prefill_id: str, session_id: str):
    from cafe.views.discord_bot.handlers.add import render_add_session

    run_prefill.call_local(prefill_id)
    # then we need to report back to the session
    prefill_result = RDLevelPrefillResult.objects.get(id=prefill_id)
    session = AddSession.objects.get(id=session_id)

    update_ok = True
    # if it's an update we need to actually do the update, since in the v2 flow they've already selected the level they want to update.
    if prefill_result.prefill_type == "update" and prefill_result.user.has_perm('cafe.change_rdlevel', prefill_result.level):
        sha1 = prefill_result.data.get('sha1')
        duplicate = RDLevel.objects.filter(sha1=sha1).first()
        # the duplicate might be the same level (i.e. the user is updating the level with the same file)
        # that's fine, it's basically a no-op, but if it's a different level, show an error
        duplicate_is_same_level = duplicate and duplicate.id == prefill_result.level.id
        if duplicate and not duplicate_is_same_level:
            session.phase = AddSessionPhase.ERROR_DUPLICATE
            prefill_result.level = duplicate
            prefill_result.save()
            update_ok = False
        else:
            if prefill_result.data['icon_url'] is None:
                prefill_result.data['icon_url'] = ''
            for key, value in prefill_result.data.items():
                setattr(prefill_result.level, key, value)
            # if it's NR'ed, bump it back to pending
            # unless it's the same level, because otherwise a user could spam the same level to re-request a review on the exact same level
            if prefill_result.level.approval == -1 and not duplicate_is_same_level:
                prefill_result.level.approval = 0
            prefill_result.level.save()

    session.prefill = prefill_result
    if update_ok:
        session.phase = AddSessionPhase.COMPLETE
    session.save()
    with httpx.Client() as client:
        url = f"https://discord.com/api/v10/webhooks/{DISCORD_CLIENT_ID}/{session.interaction_token}/messages/@original"
        payload = render_add_session(session)['data']
        client.patch(url, json=payload)

    # we should react if:
    #  - it's a new level and it was created
    #  - it's an update and the update was successful
    # but not if:
    #. - the level already exists
    #. - they're doing the prepost flow
    should_react = (
        session.channel_id and
        session.message_id and
        update_ok and
        not session.prefill.go_to_prepost and
        session.prefill.level is not None
    )
    print("Should react:", should_react)
    if should_react:
        react_to_message(session.channel_id, session.message_id, "✅")

@db_task(priority=200)
def run_prefill(prefill_id: str):
    prefill_result = RDLevelPrefillResult.objects.get(id=prefill_id)
    try:
        with TemporaryFile(mode="w+b") as f:
            with httpx.Client() as client:
                resp = client.get(prefill_result.url)
                resp.raise_for_status()
                for chunk in resp.iter_bytes():
                    f.write(chunk)
            f.seek(0)

            use_quick = prefill_result.prefill_type == "update" and not prefill_result.overwrite_metadata

            level = vitals_quick(f) if use_quick else vitals(f)

            urls = upload_files(level, f)

            payload = msgspec.structs.asdict(level)
            payload['rdzip_url'] = urls.rdzip_url
            payload['image_url'] = urls.image_url
            payload['icon_url'] = urls.icon_url
            payload['thumb_url'] = urls.thumb_url
            del payload['image']
            del payload['thumb']
            del payload['icon']

            prefill_result.data = payload

            # the divergence point.
            if (not prefill_result.go_to_prepost) and prefill_result.prefill_type == "new":
                # we should make a level!
                try:
                    with transaction.atomic():
                        level = make_level_from_prefill(prefill_result)
                        level.save()
                        prefill_result.level = level
                        prefill_result.ready = True
                        prefill_result.save()
                except IntegrityError:
                    # the level probably already exists.
                    # just set the data, we'll display the dupe level on screen later.
                    prefill_result.ready = True
                    prefill_result.save()
            else:
                # displaying the prefill edit screen.
                # just set the data and we're done
                prefill_result.ready = True
                prefill_result.save()

    except Exception as e:
        # Capture exception with isolated context for better debugging
        with sentry_sdk.push_scope() as scope:
            scope.set_context("prefill_task", {
                "prefill_id": prefill_id,
                "url": prefill_result.url,
                "task": "run_prefill"
            })
            sentry_sdk.capture_exception(e)
        prefill_result.errors = traceback.format_exc()
        prefill_result.save()