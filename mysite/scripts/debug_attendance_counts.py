from home.models import Professor, Session
p = Professor.objects.first()
print('Professor:', p)
for c in (p.courses.all() if p else []):
    print('Course', c.id, c.course_name)
    for s in Session.objects.filter(course=c).order_by('-date'):
        print(' Session', s.id, s.date, s.session_number, 'att_count=', s.attendance_records.filter(status__in=['present','late']).count())
        for a in s.attendance_records.all()[:10]:
            print('   Att:', a.id, a.student.name, a.status, a.calculated_fee)
