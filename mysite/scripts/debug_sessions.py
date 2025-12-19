from home.models import Professor, Session
p = Professor.objects.first()
print('PROFESSOR:', p)
if p:
    courses = list(p.courses.all())
    print('COURSES COUNT:', len(courses))
    for c in courses:
        qs = Session.objects.filter(course=c)
        print('Course', c.id, c.course_name, 'sessions_count=', qs.count())
        for s in qs:
            print('  session', s.id, s.date, s.session_number, 'start', s.start_time, 'end', s.end_time)
else:
    print('No professor found')
