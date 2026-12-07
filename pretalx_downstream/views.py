from django.contrib import messages
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView

from pretalx.common.ui import Button
from pretalx.common.views.mixins import PermissionRequired

from .forms import UpstreamSettingsForm
from .tasks import SYNC_ERRORS, get_last_sync, task_refresh_upstream_schedule


class UpstreamSettings(PermissionRequired, FormView):
    form_class = UpstreamSettingsForm
    permission_required = "event.update_event"
    template_name = "pretalx_downstream/settings.html"

    def get_success_url(self):
        return self.request.path

    def form_valid(self, form):
        form.save()
        if form.has_changed():
            self.request.event.log_action(
                "pretalx_downstream.settings.update",
                person=self.request.user,
                orga=True,
                data={k: form.cleaned_data.get(k) for k in form.changed_data},
            )
        return super().form_valid(form)

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        action = request.POST.get("action", "save")
        if action == "refresh":
            try:
                task_refresh_upstream_schedule.apply_async(
                    args=(request.event.slug,), ignore_result=True
                )
                messages.success(request, _("Refreshing schedule …"))
            except SYNC_ERRORS as e:
                messages.error(
                    request, _("Failure when processing remote schedule: ") + str(e)
                )
        return response

    def get_object(self):
        return self.request.event

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        return {"obj": self.request.event, "attribute_name": "settings", **kwargs}

    def get_context_data(self, **kwargs):
        kwargs = super().get_context_data(**kwargs)
        return {
            "last_pulled": get_last_sync(self.request.event),
            "submit_buttons": [
                Button(name="action", value="save"),
                Button(
                    name="action",
                    value="refresh",
                    label=_("Check for new talks"),
                    color="secondary",
                ),
            ],
            **kwargs,
        }
