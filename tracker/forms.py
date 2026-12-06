from django import forms

from .models import Direction, Project, Sprint, Task, TrackerProfile
from .services import OPEN_STATUSES, after_status_change, get_sprint, parse_plan, plan_choices, shift_month


class TaskForm(forms.ModelForm):
    plan = forms.ChoiceField(label="Когда")

    class Meta:
        model = Task
        fields = ["title", "note", "project", "direction", "status", "urgency", "effort", "due_date",
                  "waiting_for", "remind_on", "repeat", "is_pinned"]
        widgets = {
            "title": forms.TextInput(attrs={"maxlength": 140, "autocomplete": "off", "enterkeyhint": "done"}),
            "note": forms.Textarea(attrs={"rows": 3, "maxlength": 2000}),
            "urgency": forms.RadioSelect,
            "effort": forms.RadioSelect,
            "repeat": forms.RadioSelect,
            "waiting_for": forms.TextInput(attrs={"maxlength": 80, "autocomplete": "off", "placeholder": "Ответ App Store, оплата…"}),
            "remind_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "status": forms.RadioSelect,
            "due_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }

    def __init__(self, *args, owner, profile, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner, self.profile = owner, profile
        self.is_new = self.instance._state.adding
        self._old_status = self.instance.status
        projects = Project.objects.filter(owner=owner, is_archived=False)
        if self.instance.project_id:
            projects = projects | Project.objects.filter(pk=self.instance.project_id, owner=owner)
        self.fields["project"].queryset = projects.distinct()
        self.fields["project"].required = False
        self.fields["project"].empty_label = "Без проекта"
        self.fields["urgency"].choices = Task.URGENCY_CHOICES  # без пустого варианта
        self.fields["direction"].queryset = Direction.objects.filter(owner=owner)
        self.fields["direction"].required = False
        self.fields["direction"].empty_label = "Без направления"
        self.fields["repeat"].choices = Task.REPEAT_CHOICES
        self.fields["repeat"].required = False
        self.fields["effort"].choices = Task.EFFORT_CHOICES
        self.fields["effort"].required = False
        self.fields["status"].choices = [c for c in Task.STATUS_CHOICES if c[0] != Task.DROPPED]
        extra = self.instance.sprint.key if self.instance.sprint_id else (self.initial.get("plan") or None)
        self.fields["plan"].choices = plan_choices(profile, extra)
        if self.is_new:
            for name in ("note", "status", "is_pinned", "waiting_for", "remind_on"):
                del self.fields[name]
            self.fields["urgency"].initial = 0
        else:
            self.fields["plan"].initial = self.instance.sprint.key if self.instance.sprint_id else "backlog"

    def clean_title(self):
        title = self.cleaned_data["title"].strip()
        if not title:
            raise forms.ValidationError("Напиши, что нужно сделать.")
        return title

    def clean_effort(self):
        return self.cleaned_data.get("effort") or 0

    def clean_plan(self):
        value = self.cleaned_data["plan"]
        try:
            parse_plan(value)
        except ValueError:
            raise forms.ValidationError("Неверный месяц.")
        return value

    def clean_is_pinned(self):
        pinned = self.cleaned_data.get("is_pinned")
        if pinned:
            others = Task.objects.filter(owner=self.owner, is_pinned=True, status__in=OPEN_STATUSES)
            if not self.is_new:
                others = others.exclude(pk=self.instance.pk)
            if others.count() >= Task.MAX_PINNED:
                raise forms.ValidationError(f"В фокусе максимум {Task.MAX_PINNED} задачи.")
        return pinned

    def clean(self):
        data = super().clean()
        direction, project = data.get("direction"), data.get("project")
        if direction and (not project or direction.project_id != project.pk):
            self.add_error("direction", "Направление из другого проекта.")
        if self.is_new:
            active = Task.objects.filter(owner=self.owner, status__in=OPEN_STATUSES).count()
            if active >= Task.MAX_ACTIVE_PER_USER:
                raise forms.ValidationError("Слишком много активных задач. Закрой или отмени лишние.")
        return data

    def save(self, commit=True):
        task = super().save(commit=False)
        task.owner = self.owner
        new_status = task.status
        task.status = self._old_status
        task.apply_status(new_status)
        target = parse_plan(self.cleaned_data["plan"])
        task.sprint = get_sprint(self.owner, *target) if target else None
        if task.status == Task.DONE and task.sprint is None:
            today = self.profile.today()
            task.sprint = get_sprint(self.owner, today.year, today.month)
        task.clean()  # чужие проект/спринт/направление недопустимы
        if commit:
            task.save()
            after_status_change(task, self._old_status, self.profile)
        return task


class ProjectForm(forms.ModelForm):
    class Meta:
        model = Project
        fields = ["name", "kind", "color", "emoji", "description", "deadline", "status"]
        widgets = {
            "name": forms.TextInput(attrs={"maxlength": 60, "autocomplete": "off"}),
            "kind": forms.RadioSelect,
            "color": forms.RadioSelect,
            "emoji": forms.TextInput(attrs={"maxlength": 8}),
            "description": forms.TextInput(attrs={"maxlength": 280}),
            "deadline": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "status": forms.RadioSelect,
        }

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.is_new = self.instance._state.adding
        self.fields["kind"].choices = Project.KIND_CHOICES
        self.fields["color"].choices = [(c, c) for c in Project.COLORS]
        self.fields["status"].choices = Project.STATUS_CHOICES
        if self.is_new:
            del self.fields["status"]
            self.fields["kind"].initial = Project.KIND_PROJECT
            self.fields["color"].initial = Project.COLORS[Project.objects.filter(owner=owner).count() % len(Project.COLORS)]

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Нужно название.")
        # Сравнение в Python, а не iexact: не зависит от БД (у SQLite кириллица не нечувствительна к регистру).
        others = Project.objects.filter(owner=self.owner)
        if not self.is_new:
            others = others.exclude(pk=self.instance.pk)
        if name.casefold() in {n.casefold() for n in others.values_list("name", flat=True)}:
            raise forms.ValidationError("Проект с таким названием уже есть.")
        return name

    def clean(self):
        data = super().clean()
        if self.is_new and Project.objects.filter(owner=self.owner).count() >= Project.MAX_PER_USER:
            raise forms.ValidationError(f"Не больше {Project.MAX_PER_USER} проектов.")
        return data

    def save(self, commit=True):
        project = super().save(commit=False)
        project.owner = self.owner
        if project.kind == Project.KIND_AREA:
            project.deadline = None
        if self.is_new:
            project.position = Project.objects.filter(owner=self.owner).count()
        if commit:
            project.save()
        return project


class ProfileForm(forms.ModelForm):
    day_start_hour = forms.TypedChoiceField(
        label="Начало дня", coerce=int, choices=[(h, f"{h}:00") for h in range(0, 7)]
    )

    wip_limit = forms.TypedChoiceField(
        label="Лимит «В работе»", coerce=int, required=False, empty_value=None,
        choices=[(0, "Без лимита")] + [(n, str(n)) for n in (2, 3, 4, 5, 6, 8)],
    )

    class Meta:
        model = TrackerProfile
        fields = ["day_start_hour", "default_view", "wip_limit"]
        widgets = {"default_view": forms.RadioSelect}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["default_view"].choices = TrackerProfile.VIEW_CHOICES

    def clean_wip_limit(self):
        value = self.cleaned_data.get("wip_limit")
        return self.instance.wip_limit if value is None else value


class GoalForm(forms.ModelForm):
    class Meta:
        model = Sprint
        fields = ["goal"]


class RetroForm(forms.ModelForm):
    class Meta:
        model = Sprint
        fields = ["retro"]
        widgets = {"retro": forms.Textarea(attrs={"rows": 3, "maxlength": 1000})}


class DirectionForm(forms.ModelForm):
    class Meta:
        model = Direction
        fields = ["name"]
        widgets = {"name": forms.TextInput(attrs={"maxlength": 40, "autocomplete": "off"})}

    def __init__(self, *args, owner, project, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner, self.project = owner, project
        self.is_new = self.instance._state.adding

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Нужно название.")
        others = Direction.objects.filter(project=self.project)
        if not self.is_new:
            others = others.exclude(pk=self.instance.pk)
        if name.casefold() in {n.casefold() for n in others.values_list("name", flat=True)}:
            raise forms.ValidationError("Такое направление уже есть.")
        return name

    def clean(self):
        data = super().clean()
        if self.is_new and Direction.objects.filter(project=self.project).count() >= Direction.MAX_PER_PROJECT:
            raise forms.ValidationError(f"Не больше {Direction.MAX_PER_PROJECT} направлений в проекте.")
        return data

    def save(self, commit=True):
        d = super().save(commit=False)
        d.owner, d.project = self.owner, self.project
        if self.is_new:
            d.position = Direction.objects.filter(project=self.project).count()
        if commit:
            d.save()
        return d
