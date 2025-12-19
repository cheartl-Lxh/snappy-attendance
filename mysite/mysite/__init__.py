import pymysql
# 让Django识别pymysql为MySQLdb（Django传统依赖）
pymysql.install_as_MySQLdb()