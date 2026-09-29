-- ===========================================================
-- 数据库: dfrhn_oss_test
-- 导出时间: 2026-09-20 16:41:10
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_oss_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_oss_test`;


-- BASE TABLE: `file_info`  (文件记录表)
CREATE TABLE `file_info` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `FILE_URL` varchar(200) DEFAULT NULL COMMENT '文件路径',
  `GEN_TIME` datetime NOT NULL COMMENT '生成时间',
  `MEMO` varchar(400) DEFAULT NULL COMMENT '备注',
  `GEN_MONTH` int NOT NULL DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int NOT NULL DEFAULT '20220519' COMMENT '生成日',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='文件记录表';

-- BASE TABLE: `image_category`  (图片分类表)
CREATE TABLE `image_category` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `PARENT_ID` bigint NOT NULL COMMENT '父分类ID',
  `NAME` varchar(60) NOT NULL COMMENT '名称',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='图片分类表';

-- BASE TABLE: `image_record`  (图片记录表)
CREATE TABLE `image_record` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `IMAGE_CATEGORY_ID` bigint NOT NULL COMMENT '图片分类ID',
  `IMAGE_URL` varchar(200) DEFAULT NULL COMMENT '图片路径',
  `GEN_TIME` datetime DEFAULT NULL COMMENT '生成时间',
  `MEMO` varchar(400) DEFAULT NULL COMMENT '备注',
  `GEN_MONTH` int DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int DEFAULT '20220519' COMMENT '生成日',
  `TENANT_ID` bigint NOT NULL COMMENT '租户ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='图片记录表';

-- BASE TABLE: `system_oss_config`  (对象存储配置表)
CREATE TABLE `system_oss_config` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `NAME` varchar(100) NOT NULL COMMENT '阿里云对象存储',
  `OSS_TYPE` varchar(40) NOT NULL COMMENT '类型',
  `ENDPOINT` varchar(200) NOT NULL COMMENT '终端网址',
  `BUCKET_NAME` varchar(60) NOT NULL COMMENT '桶名称',
  `ACCESS_KEY_ID` varchar(100) NOT NULL COMMENT '配置',
  `ACCESS_KEY_SECRET` varchar(200) NOT NULL COMMENT '访问秘钥',
  `REGION` varchar(60) DEFAULT NULL COMMENT '区域（阿里云&腾讯云）',
  `FILE_STORE_DIR` varchar(60) NOT NULL COMMENT '文件存储目录',
  `FILE_SERVER_URL` varchar(200) NOT NULL COMMENT '文件服务器URL',
  `ROOT_DIR` varchar(60) DEFAULT 'dop' COMMENT '根目录',
  `VIDEO_BUCKET_NAME` varchar(60) DEFAULT NULL COMMENT '视频桶名称',
  `VIDEO_SERVER_URL` varchar(200) DEFAULT NULL COMMENT '视频服务器URL',
  `VIDEO_USER_ID` varchar(100) DEFAULT NULL COMMENT '视频用户ID',
  `FILE_ZIP_PASSWORD` varchar(256) DEFAULT 'D$t147Qq@^ZEdcTgb478Prx?#4%*+A==' COMMENT '文件压缩密码',
  PRIMARY KEY (`ID`),
  KEY `IDX_OSS_CONFIG_CREATE_TIME` (`CREATE_TIME`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='对象存储配置表';

-- BASE TABLE: `system_oss_record`  (对象存储记录表)
CREATE TABLE `system_oss_record` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `GROUP_NAME` varchar(100) NOT NULL COMMENT '文件组名',
  `FILE_URL` varchar(200) NOT NULL COMMENT '文件URL',
  `OSS_TYPE` varchar(40) NOT NULL COMMENT '类型',
  `GEN_TIME` datetime NOT NULL COMMENT '生成时间',
  `GEN_MONTH` int NOT NULL DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int NOT NULL DEFAULT '20220519' COMMENT '生成日',
  `FILE_NAME` varchar(200) DEFAULT NULL COMMENT '文件名',
  `FILE_SIZE` bigint DEFAULT '0' COMMENT '文件大小',
  `FILE_MD5` varchar(200) DEFAULT NULL COMMENT '文件MD5',
  `OPT_YEAR` int DEFAULT '202205' COMMENT '操作年',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='对象存储记录表';

-- BASE TABLE: `video_category`  (视频分类表)
CREATE TABLE `video_category` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `PARENT_ID` bigint NOT NULL COMMENT '父分类ID',
  `NAME` varchar(60) NOT NULL COMMENT '名称',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视频分类表';

-- BASE TABLE: `video_opt_record`  (视频操作记录表)
CREATE TABLE `video_opt_record` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `VIDEO_RECORD_ID` bigint NOT NULL COMMENT '视频记录ID',
  `OPT_TIME` datetime NOT NULL COMMENT '操作时间',
  `OPT_CONTENT` varchar(40) NOT NULL COMMENT '操作内容',
  `OPERATOR_TYPE` varchar(40) NOT NULL COMMENT '操作人类型',
  `OPERATOR_ID` bigint NOT NULL COMMENT '操作人ID',
  `OPERATOR_NAME` varchar(100) NOT NULL COMMENT '操作人',
  `OPT_YEAR` int NOT NULL DEFAULT '202205' COMMENT '操作年',
  `OPT_MONTH` int NOT NULL DEFAULT '202205' COMMENT '操作月',
  `OPT_DAY` int NOT NULL DEFAULT '20220519' COMMENT '操作日',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视频操作记录表';

-- BASE TABLE: `video_record`  (视频记录表)
CREATE TABLE `video_record` (
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  `VIDEO_CATEGORY_ID` bigint NOT NULL COMMENT '视频分类ID',
  `VIDEO_URL` varchar(200) DEFAULT NULL COMMENT '视频路径',
  `GEN_TIME` datetime DEFAULT NULL COMMENT '生成时间',
  `MEMO` varchar(400) DEFAULT NULL COMMENT '备注',
  `GEN_MONTH` int DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int DEFAULT '20220519' COMMENT '生成日',
  `TENANT_ID` bigint NOT NULL,
  `GEN_YEAR` int DEFAULT '202205' COMMENT '生成年',
  `FLOW_STATUS` varchar(20) DEFAULT 'APPLIED' COMMENT '状态',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视频记录表';
