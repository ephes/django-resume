from django import forms

from django_resume.models import Resume


def validate_resume_slug(slug: str) -> None:
    """Refuse ``cv``: ``/cv/cv/`` is the old address of a CV and redirects to itself."""
    if slug == "cv":
        raise forms.ValidationError(
            "The slug “cv” is used for other pages. Choose a different slug."
        )


class ResumeForm(forms.ModelForm):
    class Meta:
        model = Resume
        fields = ["name", "slug"]

    def clean_slug(self) -> str:
        slug = self.cleaned_data["slug"]
        validate_resume_slug(slug)
        return slug


class JsonResumeImportForm(forms.Form):
    file = forms.FileField(label="JSON Resume file", required=False)
    source_url = forms.URLField(label="JSON Resume URL", required=False)
    slug = forms.SlugField(
        max_length=Resume._meta.get_field("slug").max_length,
        validators=[validate_resume_slug],
    )
    name = forms.CharField(
        max_length=Resume._meta.get_field("name").max_length,
        required=False,
    )
    portable_only = forms.BooleanField(required=False)

    def clean(self):
        cleaned_data = super().clean()
        has_file = bool(cleaned_data.get("file"))
        has_url = bool(cleaned_data.get("source_url"))
        if has_file == has_url:
            raise forms.ValidationError(
                "Provide either a JSON Resume file or a JSON Resume URL."
            )
        return cleaned_data
