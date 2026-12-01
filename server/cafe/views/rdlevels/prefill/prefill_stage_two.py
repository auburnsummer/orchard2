import msgspec
from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from rules.contrib.views import objectgetter, permission_required

from cafe.bridge.response import Response
from cafe.models.rdlevels.prefill import RDLevelPrefillResult
from cafe.models.rdlevels.rdlevel import RDLevel
from cafe.tasks.react_to_message import react_to_message
from cafe.tasks.run_prefill import make_level_from_prefill
from cafe.views.rdlevels.common import AddLevelPayload
from cafe.views.types import AuthenticatedHttpRequest


class PrefillStageTwoPayload(forms.Form):
    prefill = forms.CharField()

@permission_required('cafe.can_make_levels_from_rdlevelprefillresult', fn=objectgetter(RDLevelPrefillResult, 'prefill_id'))
def prefill_stage_two(request: AuthenticatedHttpRequest, prefill_id: str):
    prefill = get_object_or_404(RDLevelPrefillResult, pk=prefill_id)
    add_session = prefill.add_session

    def _react():
        if add_session is not None:
            react_to_message(add_session.channel_id, add_session.message_id, "✅")

    def react():
        transaction.on_commit(_react)

    if request.method == 'POST':
        if prefill.prefill_type == 'new':
            # we're adding a level. JSON encoded data is provided by the client in the "prefill" form property.
            form = PrefillStageTwoPayload(request.POST)
            if form.is_valid():
                prefill_data: str = form.cleaned_data.get("prefill")
                try:
                    parsed = msgspec.json.decode(prefill_data, type=AddLevelPayload)
                    level = make_level_from_prefill(prefill, msgspec.structs.asdict(parsed))
                    with transaction.atomic():
                        level.save()
                        prefill.delete()
                        if add_session is not None:
                            react()

                    new_level_id = level.id
                    return redirect("cafe:level_view", new_level_id)
                except msgspec.ValidationError:
                    messages.error(request, "An error occurred validating the level") 
            else:
                messages.error(request, "An error occurred validating the form")
        if prefill.prefill_type == 'update':
            # we're updating a level. The level ID is provided by the client in the "prefill" form property.
            form = PrefillStageTwoPayload(request.POST)
            if form.is_valid():
                level_id: str = form.cleaned_data.get("prefill")
                try:
                    level = get_object_or_404(RDLevel, pk=level_id)
                    if not request.user.has_perm('cafe.change_rdlevel', level):
                        messages.error(request, "You do not have permission to edit this level")
                    else:
                        if prefill.data['icon_url'] is None:
                            prefill.data['icon_url'] = ''
                        for key, value in prefill.data.items():
                            setattr(level, key, value)
                        # if it's NR'ed, bump it back to pending
                        if level.approval == -1:
                            level.approval = 0
                        with transaction.atomic():
                            level.save()
                            prefill.delete()
                            if add_session is not None:
                                react()

                        messages.success(request, "Level link updated successfully")

                        return redirect("cafe:level_view", level.id)
                except msgspec.ValidationError:
                    messages.error(request, "An error occurred validating the level")
            else:
                messages.error(request, "An error occurred validating the form")

    # we're viewing the prefill. 
    # if it's "update", we should show them a list of matches of what level we think they want.
    potential_matches = []
    if prefill.prefill_type == 'update' and prefill.ready:
        matches = RDLevel.objects.filter(song_raw=prefill.data['song_raw'], artist_raw=prefill.data['artist_raw'])
        potential_matches.extend(match for match in matches if request.user.has_perm('cafe.change_rdlevel', match))

    # check if level already exists.
    # unfortunately discord API does not expose the sha1 of attachment so we can't do this until after prefill completes.
    existing_level = None
    if prefill.ready:
        try:
            existing_level = RDLevel.objects.get(sha1=prefill.data['sha1'])
        except RDLevel.DoesNotExist:
            existing_level = None

    render_data = {
        "prefill": prefill.to_dict(),
        "potential_matches": [m.to_dict() for m in potential_matches],
        "existing_level": existing_level.to_dict() if existing_level else None,
    }
    return Response(request, request.resolver_match.view_name, render_data)