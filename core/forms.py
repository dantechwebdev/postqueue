import os
from zoneinfo import available_timezones
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from .models import Draft, Profile
from .media_validation import validate_upload, MediaValidationError, VIDEO_EXT, IMAGE_EXT

User=get_user_model()

class RegisterForm(UserCreationForm):
    email=forms.EmailField(required=True)
    timezone=forms.ChoiceField(choices=[(tz,tz) for tz in sorted(available_timezones())],initial="UTC")
    class Meta:
        model=User; fields=["username","email","password1","password2"]
    def clean_email(self):
        email=self.cleaned_data["email"].lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

class ProfileForm(forms.ModelForm):
    timezone=forms.ChoiceField(choices=[(tz,tz) for tz in sorted(available_timezones())])
    class Meta: model=Profile; fields=["display_name","timezone"]

class DraftForm(forms.ModelForm):
    class Meta:
        model=Draft
        fields=["kind","title","caption","hashtags","file","width","height","duration_seconds"]
        widgets={"caption":forms.Textarea(attrs={"rows":4})}
    def clean(self):
        data=super().clean(); kind=data.get("kind"); f=data.get("file")
        if kind in ("video","image"):
            if not f and not self.instance.pk:
                raise forms.ValidationError(f"A file is required for {kind} drafts.")
            if f:
                # Signature + extension + MIME consistency (never trust
                # the client-supplied name/type alone).
                try:
                    info=validate_upload(f,kind)
                except MediaValidationError as e:
                    raise forms.ValidationError(str(e))
                data["_media_info"]=info
                if info.get("width") and not data.get("width"):
                    data["width"]=info["width"]
                if info.get("height") and not data.get("height"):
                    data["height"]=info["height"]
                if f.size>settings.MAX_UPLOAD_BYTES:
                    raise forms.ValidationError(
                        f"File is {f.size//(1024*1024)} MB; maximum is {settings.MAX_UPLOAD_BYTES//(1024*1024)} MB.")
        if kind=="text" and not (data.get("caption") or "").strip():
            raise forms.ValidationError("Text drafts need caption/body text.")
        return data

class ScheduleForm(forms.Form):
    account=forms.IntegerField(widget=forms.HiddenInput)
    date=forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    time=forms.TimeField(widget=forms.TimeInput(attrs={"type":"time"}))
    caption_override=forms.CharField(required=False,widget=forms.Textarea(attrs={"rows":3}),
        help_text="Optional per-platform caption override.")

class BulkScheduleForm(forms.Form):
    accounts=forms.MultipleChoiceField(choices=[],widget=forms.CheckboxSelectMultiple)
    start_date=forms.DateField(widget=forms.DateInput(attrs={"type":"date"}))
    time=forms.TimeField(widget=forms.TimeInput(attrs={"type":"time"}),initial="18:00")
    interval_days=forms.IntegerField(min_value=1,initial=1,label="Every N days")
    per_day=forms.IntegerField(min_value=1,initial=1,label="Drafts per posting day")
    def __init__(self,*args,account_choices=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["accounts"].choices=account_choices or []
