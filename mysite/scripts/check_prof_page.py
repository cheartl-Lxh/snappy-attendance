from home.models import Professor
from django.test import Client
from django.contrib.auth import get_user_model
User = get_user_model()
p = Professor.objects.first()
print('Professor user:', p.user.username if p else None)
client = Client()
user = User.objects.get(username=p.user.username)
client.force_login(user)
resp = client.get('/professor/')
print('status', resp.status_code)
content = resp.content.decode('utf-8')
print('contains header:', '签到记录（按课次）' in content)
# print a small excerpt around the header
idx = content.find('签到记录（按课次）')
print('index', idx)
if idx!=-1:
    print(content[max(0,idx-200):idx+200])
