# mysite/create_students_simple.py
import os
import django

# 设置Django环境
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')
django.setup()

from django.contrib.auth.models import User
from home.models import Student

# 学生姓名列表 - 在这里添加你的学生名字
STUDENT_NAMES = [
    "黄彦嘉",
    "颜欣悦", 
    "李俊辰",
    "麻玉泽",
    "杨欣宇",
    "农翔麟",
    "潘岳盛",
    "赵浩然",
    # 在这里添加更多学生姓名...
]

def create_students():
    """创建学生账号"""
    print(f"开始创建 {len(STUDENT_NAMES)} 个学生账号...")
    
    accounts = []
    
    for index, name in enumerate(STUDENT_NAMES, 1):
        # 生成用户名（避免特殊字符）
        username = f"student{index:03d}"  # student001, student002等
        
        # 生成邮箱
        email = f"{username}@school.edu"
        
        # 默认密码
        password = "123456"
        
        try:
            # 创建用户
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=name
            )
            
            # 创建学生记录
            student = Student.objects.create(
                user=user,
                name=name
            )
            
            print(f"✅ 创建成功: {name}")
            print(f"   用户名: {username}")
            print(f"   密码: {password}")
            print(f"   学生ID: {student.id}")
            print("-" * 30)
            
            accounts.append({
                '序号': index,
                '姓名': name,
                '用户名': username,
                '密码': password,
                '邮箱': email
            })
            
        except Exception as e:
            print(f"❌ 创建失败 {name}: {str(e)}")
    
    # 保存账号信息到文件
    save_accounts_to_file(accounts)
    
    print(f"\n🎉 完成！成功创建 {len(accounts)}/{len(STUDENT_NAMES)} 个学生账号")
    print(f"账号信息已保存到 '学生账号信息.txt'")

def save_accounts_to_file(accounts):
    """保存账号信息到文件"""
    with open('学生账号信息.txt', 'w', encoding='utf-8') as f:
        f.write("学生账号信息表\n")
        f.write("=" * 50 + "\n\n")
        
        f.write("序号\t姓名\t用户名\t密码\t邮箱\n")
        f.write("-" * 50 + "\n")
        
        for acc in accounts:
            f.write(f"{acc['序号']}\t{acc['姓名']}\t{acc['用户名']}\t{acc['密码']}\t{acc['邮箱']}\n")

if __name__ == "__main__":
    create_students()