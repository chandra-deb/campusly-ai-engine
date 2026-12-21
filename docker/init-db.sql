SELECT 'CREATE DATABASE campusly_ai_test OWNER campusly_ai'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'campusly_ai_test')\gexec
