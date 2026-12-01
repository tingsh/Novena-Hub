from django.contrib import admin

from .models import SupportCase


@admin.register(SupportCase)
class SupportCaseAdmin(admin.ModelAdmin):
    list_display = ("case_number", "subject", "category", "team", "requester_email", "status", "created_at")
    list_filter = ("status", "category", "created_at")
    search_fields = ("subject", "message", "requester_email", "requester_name", "team__name")
    readonly_fields = (
        "case_number",
        "team",
        "requester",
        "requester_name",
        "requester_email",
        "category",
        "subject",
        "message",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def get_search_results(self, request, queryset, search_term):
        queryset, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        if search_term.isdigit():
            case_pk = int(search_term) - 10_000_000
            if case_pk > 0:
                queryset |= self.model.objects.filter(pk=case_pk)
        return queryset, may_have_duplicates
