from datetime import date
from django import forms
from .models import AttendanceRateRule, CourseTimeSlot


class RateRuleForm(forms.ModelForm):
    """人数-单价规则表单"""

    class Meta:
        model = AttendanceRateRule
        fields = ['course', 'min_students', 'max_students', 'price_per_student', 'effective_from', 'effective_to']
        labels = {
            'course': '选择课程',
            'min_students': '最低人数',
            'max_students': '最高人数',
            'price_per_student': '单人单价(元/人/节)',
            'effective_from': '生效日期',
            'effective_to': '失效日期(可选)',
        }
        widgets = {
            'course': forms.Select(attrs={'class': 'form-select shadow-sm'}),
            'min_students': forms.NumberInput(attrs={'class': 'form-control shadow-sm', 'min': '1'}),
            'max_students': forms.NumberInput(attrs={'class': 'form-control shadow-sm', 'min': '1'}),
            'price_per_student': forms.NumberInput(attrs={'class': 'form-control shadow-sm', 'step': '0.01', 'min': '0'}),
            'effective_from': forms.DateInput(attrs={'class': 'form-control shadow-sm', 'type': 'date'}),
            'effective_to': forms.DateInput(attrs={'class': 'form-control shadow-sm', 'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['effective_from'].initial = date(2000, 1, 1)
        self.fields['effective_to'].required = False

    def clean(self):
        cleaned_data = super().clean()
        min_students = cleaned_data.get('min_students')
        max_students = cleaned_data.get('max_students')
        eff_from = cleaned_data.get('effective_from')
        eff_to = cleaned_data.get('effective_to')

        if min_students and max_students and max_students < min_students:
            raise forms.ValidationError("最高人数必须大于等于最低人数")
        if eff_from and eff_to and eff_to < eff_from:
            raise forms.ValidationError("失效日期不能早于生效日期")
        return cleaned_data


class TimeSlotForm(forms.ModelForm):
    """时间段表单"""

    class Meta:
        model = CourseTimeSlot
        fields = ['course', 'start_time', 'end_time', 'slot_name', 'order']
        labels = {
            'course': '选择课程',
            'start_time': '开始时间',
            'end_time': '结束时间',
            'slot_name': '时间段名称',
            'order': '排序',
        }
        widgets = {
            'course': forms.Select(attrs={'class': 'form-select shadow-sm'}),
            'start_time': forms.TimeInput(attrs={'class': 'form-control shadow-sm', 'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'class': 'form-control shadow-sm', 'type': 'time'}),
            'slot_name': forms.TextInput(attrs={'class': 'form-control shadow-sm', 'placeholder': '如：第一节课、第二节课'}),
            'order': forms.NumberInput(attrs={'class': 'form-control shadow-sm', 'min': '1', 'default': '1'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')
        if start_time and end_time and end_time <= start_time:
            raise forms.ValidationError("结束时间必须大于开始时间")
        return cleaned_data
