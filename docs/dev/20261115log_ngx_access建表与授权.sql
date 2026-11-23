-- nginx 访问日志入库表（采集器写入：Filebeat Doris 插件为主选，Vector 为备选存档；
--                       两条路线见 docs/dev/ngx-filebeat-doris.md / ngx-vector-doris.md）
-- 目标环境：示例站点 Doris 192.0.2.134:30030 / demo_db
-- 说明：dynamic_partition 分区列仅支持 DATE/DATETIME，故分区键用 time(DATETIME)，
--       gen_day 保留为普通列（VARCHAR）供采集器写入（看板查询全部按 gen_day 过滤，绝不可缺）。
-- 副本数：3（对齐集群内 log_record 等既有表）

CREATE TABLE IF NOT EXISTS demo_db.log_ngx_access (
    time          DATETIME     NOT NULL,          -- $time_iso8601
    node          VARCHAR(16),                    -- demo-nginx1 / demo-nginx2（采集器注入：Filebeat fields / Vector enrich）
    server        VARCHAR(128),                   -- $server_name
    host          VARCHAR(128),                   -- 客户端 Host
    route         VARCHAR(16),                    -- map 推导：iims / other
    remote_addr   VARCHAR(64),
    xff           VARCHAR(256),
    method        VARCHAR(8),
    uri           VARCHAR(2048),
    status        INT,
    bytes_sent    BIGINT,
    request_length BIGINT,
    request_time  DOUBLE,
    upstream_addr VARCHAR(512),                   -- 多值字符串，原样入仓
    upstream_status VARCHAR(128),
    upstream_response_time VARCHAR(128),
    upstream_connect_time VARCHAR(128),
    upstream_header_time VARCHAR(128),
    request_id    VARCHAR(64),
    queue_start   VARCHAR(32),                    -- 非入口时刻为 '-'
    connection    BIGINT,
    connection_requests INT,
    gen_day       VARCHAR(8),                     -- 'YYYYMMDD'，普通列，不做分区键
    INDEX idx_uri  (uri)  USING INVERTED,
    INDEX idx_xff  (xff)  USING INVERTED
)
DUPLICATE KEY(time, node)
PARTITION BY RANGE(time) ()                       -- 分区键 time（DATETIME）
DISTRIBUTED BY HASH(node) BUCKETS 1                -- 小体量 1 bucket 足够
PROPERTIES (
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-90",             -- 保留 90 天，如拍板 30 天改为 "-30"
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p",
    "dynamic_partition.time_zone" = "Asia/Shanghai",
    "replication_num" = "3"
);

-- Vector 写入账号（两台 nginx 节点）
-- 注意：该 Doris 版本不支持表级 INSERT 授权（GRANT INSERT ON TABLE 报语法错误），
--       只能用传统权限位；LOAD_PRIV 为写入权限，且仅支持库级，故授权范围是整个 demo_db。
CREATE USER IF NOT EXISTS 'ngx_writer'@'192.0.2.111' IDENTIFIED BY '';
CREATE USER IF NOT EXISTS 'ngx_writer'@'192.0.2.112' IDENTIFIED BY '';

GRANT LOAD_PRIV ON demo_db TO 'ngx_writer'@'192.0.2.111';
GRANT LOAD_PRIV ON demo_db TO 'ngx_writer'@'192.0.2.112';

-- 验证
-- SHOW PARTITIONS FROM demo_db.log_ngx_access;
-- SHOW GRANTS FOR 'ngx_writer'@'192.0.2.111';
-- SHOW GRANTS FOR 'ngx_writer'@'192.0.2.112';
