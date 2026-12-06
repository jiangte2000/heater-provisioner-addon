#!/usr/bin/with-contenv bashio

bashio::log.info "正在启动 二维码生成器 & 热水器云端数据采集服务 v1.5.4..."
exec /usr/bin/python3 -u /app.py
