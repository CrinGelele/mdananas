from django import forms


REPORTS = (
    ('almacare', 'Almacare', '.xlsx'),
    ('dm_by', 'ДМ Беларусь', '.xlsx, .xlsb'),
    ('dm_kz', 'ДМ Казахстан', '.xlsx, .xlsb'),
    ('semper', 'Semper', '.xlsx'),
)


class FileUploadForm(forms.Form):
    form_name = forms.ChoiceField(choices=[(key, title) for key, title, _ in REPORTS])
    file = forms.FileField(label='Файл')
    confirmation = forms.CharField(required=False, max_length=200)
