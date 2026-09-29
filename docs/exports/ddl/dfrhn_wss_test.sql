-- ===========================================================
-- 数据库: dfrhn_wss_test
-- 导出时间: 2026-09-20 16:41:29
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_wss_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_wss_test`;


-- BASE TABLE: `device`  (设备表)
CREATE TABLE `device` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `LOCATION_1` varchar(100) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '位置1',
  `LOCATION_2` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '位置2',
  `LOCATION_3` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '位置3',
  `CODE` varchar(20) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '编码',
  `DEVICE_STATUS` varchar(60) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态',
  `SN` varchar(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '设备号',
  `CURRENT_VERSION` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '程序版本',
  `APP_ID` varchar(40) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '应用ID',
  `APP_NAME` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '应用名称',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='设备表';

-- BASE TABLE: `device_log`  (设备日志表)
CREATE TABLE `device_log` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `DEVICE_ID` bigint NOT NULL COMMENT '设备ID',
  `DEVICE_CODE` varchar(20) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '设备编码',
  `DEVICE_SN` varchar(60) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '设备设备码',
  `FILE_NAME` varchar(100) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '日志名称',
  `FILE_URL` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '日志链接',
  `FILE_SIZE` bigint NOT NULL COMMENT '日志链接',
  `TIME_AT` datetime NOT NULL COMMENT '上传时间',
  `GEN_MONTH` int NOT NULL DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int NOT NULL DEFAULT '20220519' COMMENT '生成日',
  `LOG_START_TIME` datetime DEFAULT NULL,
  `LOG_END_TIME` datetime DEFAULT NULL,
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='设备日志表';
