import os

bind = f"127.0.0.1:{os.environ.get('PORT', '8310')}"
# One worker only: running games are kept in its memory.
workers = 1
# Every open page holds one thread for its live connection.
worker_class = "gthread"
threads = 100
control_socket_disable = True
