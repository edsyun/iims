-- ===========================================================
-- 数据库: dfrhn_lowcode_test
-- 导出时间: 2026-09-20 16:41:00
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_lowcode_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_lowcode_test`;


-- BASE TABLE: `lc_api_channel`  (接口通道表)
CREATE TABLE `lc_api_channel` (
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
  `CODE` varchar(20) NOT NULL COMMENT '编码',
  `NAME` varchar(40) NOT NULL COMMENT '名称',
  `API_CHANNEL_TYPE` varchar(20) NOT NULL DEFAULT 'ONE' COMMENT '接口通道类型',
  `SERVER_URL` varchar(512) NOT NULL COMMENT '服务器地址',
  `CONFIG` varchar(2048) NOT NULL COMMENT '配置',
  `NOTE` varchar(100) DEFAULT NULL COMMENT '备注',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='接口通道表';

-- BASE TABLE: `lc_db_source`  (数据源信息表)
CREATE TABLE `lc_db_source` (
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
  `CODE` varchar(20) NOT NULL COMMENT '编码',
  `NAME` varchar(40) NOT NULL COMMENT '数据源名称',
  `DS_ALIAS` varchar(40) NOT NULL COMMENT '数据源别名',
  `DB_TYPE` varchar(20) NOT NULL DEFAULT 'MYSQL' COMMENT '数据库类型',
  `DB_URL` varchar(1024) NOT NULL COMMENT '数据库连接字符串',
  `DB_USERNAME` varchar(20) NOT NULL COMMENT '数据库用户名',
  `DB_PASSWORD` varchar(32) NOT NULL COMMENT '数据库密码',
  `NOTE` varchar(100) DEFAULT NULL COMMENT '备注',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='数据源信息表';

-- BASE TABLE: `lc_dictionary`  (字典表)
CREATE TABLE `lc_dictionary` (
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
  `NAME` varchar(40) NOT NULL COMMENT '名称',
  `CODE` varchar(40) NOT NULL COMMENT '编码',
  `DICTIONARY_TYPE` varchar(20) NOT NULL DEFAULT 'COMMON' COMMENT '字典类型',
  `MAPPING_SQL` text COMMENT '匹配SQL',
  `API_REQUEST_WAY` tinyint(1) NOT NULL DEFAULT '0' COMMENT '接口请求方式 0:POST 1:GET',
  `API_URI` varchar(256) DEFAULT NULL COMMENT '接口相对路径',
  `API_REQUEST_PARAMS` text COMMENT '接口请求参数',
  `NOTE` varchar(100) DEFAULT NULL COMMENT '备注',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  `DB_SOURCE_CODE` varchar(20) DEFAULT NULL COMMENT '数据源编码',
  `API_CHANNEL_CODE` varchar(20) DEFAULT NULL COMMENT '接口通道编码',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='字典表';

-- BASE TABLE: `lc_dictionary_item`  (字典项表)
CREATE TABLE `lc_dictionary_item` (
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
  `DICTIONARY_ID` bigint NOT NULL COMMENT '字典ID',
  `NAME` varchar(60) NOT NULL COMMENT '名称',
  `DATA_VALUE` varchar(100) NOT NULL COMMENT '数据值',
  `NOTE` varchar(100) DEFAULT NULL COMMENT '备注',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='字典项表';

-- BASE TABLE: `lc_export_record`  (导出记录表)
CREATE TABLE `lc_export_record` (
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
  `OWNER_TYPE` varchar(20) DEFAULT NULL COMMENT '拥有者类型',
  `OWNER_ID` bigint DEFAULT NULL COMMENT '拥有者ID',
  `OWNER_NAME` varchar(60) DEFAULT NULL COMMENT '拥有者名称',
  `EXPORT_DATA_TYPE` varchar(40) NOT NULL DEFAULT 'VIEW_DATA' COMMENT '导出数据类型',
  `EXPORT_RECORD_STATUS` varchar(40) NOT NULL DEFAULT 'NEW' COMMENT '导出记录状态',
  `SQL_TEXT` longtext COMMENT 'SQL文本',
  `SUBMITTER` varchar(60) NOT NULL COMMENT '提交人',
  `SUBMIT_TIME` datetime NOT NULL COMMENT '提交时间',
  `EXPORT_START_TIME` datetime DEFAULT NULL COMMENT '导出开始时间',
  `EXPORT_END_TIME` datetime DEFAULT NULL COMMENT '执行结束时间',
  `GEN_YEAR` int NOT NULL DEFAULT '2022' COMMENT '生成年',
  `GEN_MONTH` int NOT NULL DEFAULT '202205' COMMENT '生成月',
  `GEN_DAY` int NOT NULL DEFAULT '20220519' COMMENT '生成日',
  `EXPORT_FIELD` varchar(2000) NOT NULL COMMENT '导出字段',
  `FILE_NAME` varchar(60) DEFAULT NULL COMMENT '文件名',
  `FILE_DESC` varchar(60) DEFAULT NULL COMMENT '文件描述',
  `FILE_PATH` varchar(200) DEFAULT NULL COMMENT '文件路径',
  `PARAMS_STRING` varchar(2048) DEFAULT NULL COMMENT '参数字符串',
  `EXPORT_DATA_SOURCE_OBJECT_CODE` varchar(20) DEFAULT NULL COMMENT '视图数据来源对象编码',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='导出记录表';

-- BASE TABLE: `lc_form_property`  (表单属性表)
CREATE TABLE `lc_form_property` (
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
  `VIEW_ID` bigint NOT NULL COMMENT '视图ID',
  `NAME` varchar(40) NOT NULL COMMENT '名称',
  `TITLE` varchar(40) NOT NULL COMMENT '标题',
  `COMPONENT_TYPE` varchar(20) NOT NULL DEFAULT 'TEXT' COMMENT '控件类型',
  `COMPONENT_WIDTH` int NOT NULL DEFAULT '0' COMMENT '宽度',
  `COMPONENT_DEFAULT_VALUE` varchar(100) DEFAULT NULL COMMENT '控件默认值',
  `DATA_FROM_TYPE` varchar(20) NOT NULL DEFAULT 'NONE' COMMENT '数据来源类型',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  `REQUIRED` tinyint(1) NOT NULL DEFAULT '0' COMMENT '是否非空（0.可空,1.非空）',
  `COMPONENT_DEFAULT_VALUE_TYPE` varchar(60) NOT NULL DEFAULT 'NONE' COMMENT '控件默认值类型',
  `DICTIONARY_CODE` varchar(20) DEFAULT NULL COMMENT '字典编码',
  PRIMARY KEY (`ID`),
  KEY `IDX_VIEW_ID` (`VIEW_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='表单属性表';

-- BASE TABLE: `lc_prop`  (参数表)
CREATE TABLE `lc_prop` (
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
  `CODE` varchar(40) NOT NULL COMMENT '编码',
  `REPLACEMENT` varchar(200) NOT NULL COMMENT '替换值',
  `DESCRIPTION` varchar(100) DEFAULT NULL COMMENT '描述',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='参数表';

-- BASE TABLE: `lc_table_property`  (列表属性表)
CREATE TABLE `lc_table_property` (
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
  `VIEW_ID` bigint NOT NULL COMMENT '视图ID',
  `NAME` varchar(40) NOT NULL COMMENT '名称',
  `TITLE` varchar(40) NOT NULL COMMENT '标题',
  `COMPONENT_TYPE` varchar(20) NOT NULL DEFAULT 'TEXT' COMMENT '控件类型',
  `COMPONENT_WIDTH` int NOT NULL DEFAULT '0' COMMENT '宽度',
  `NUMBER_SCALE` int NOT NULL DEFAULT '0' COMMENT '数字小数位',
  `EXTRA_PARAMS` varchar(2000) DEFAULT NULL COMMENT '额外参数',
  `ALIGN_TYPE` varchar(20) NOT NULL DEFAULT 'CENTER' COMMENT '对齐方式',
  `FORMATTER` varchar(20) NOT NULL DEFAULT 'NONE' COMMENT '格式化器',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  `ORIGINAL_DATA` tinyint(1) NOT NULL DEFAULT '0' COMMENT '是否原始数据 0:原始 1：非原始',
  `DATA_SORTABLE` tinyint(1) NOT NULL DEFAULT '0' COMMENT '数据是否可排序 0:否 1：是',
  `DICTIONARY_CODE` varchar(20) DEFAULT NULL COMMENT '字典编码',
  PRIMARY KEY (`ID`),
  KEY `IDX_VIEW_ID` (`VIEW_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='列表属性表';

-- BASE TABLE: `lc_view`  (视图信息表)
CREATE TABLE `lc_view` (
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
  `VIEW_TYPE` varchar(20) NOT NULL DEFAULT 'TABLE_VIEW' COMMENT '视图类型',
  `VIEW_SHOW_TYPE` varchar(20) NOT NULL DEFAULT 'PC' COMMENT '视图展示类型',
  `CODE` varchar(20) NOT NULL COMMENT '编码',
  `NAME` varchar(40) NOT NULL COMMENT '视图名称',
  `DATA_SET_TYPE` varchar(20) NOT NULL DEFAULT 'SQL' COMMENT '数据集类型',
  `DATA_SET_SQL` text COMMENT '数据集SQL',
  `API_REQUEST_WAY` tinyint(1) NOT NULL DEFAULT '0' COMMENT '接口请求方式 0:POST 1:GET',
  `API_URI` varchar(256) DEFAULT NULL COMMENT '接口相对路径',
  `API_REQUEST_PARAMS` text COMMENT '接口请求参数',
  `MENU_URL` varchar(256) NOT NULL COMMENT '菜单URL',
  `PAGE_SIZE` int NOT NULL COMMENT '分页大小',
  `QUERY_FORM_COLUMN_SIZE` tinyint(1) NOT NULL DEFAULT '0' COMMENT '查询表单列数（如果设0，代表响应式控制）',
  `NOTE` varchar(100) DEFAULT NULL COMMENT '备注',
  `STATUS` tinyint(1) NOT NULL DEFAULT '0' COMMENT '状态',
  `LATEST_VERSION_NUM` varchar(20) DEFAULT NULL COMMENT '最新版本',
  `PUBLISHED_VERSION_NUM` varchar(20) DEFAULT NULL COMMENT '发布版本',
  `MS_NAME` varchar(60) DEFAULT NULL COMMENT '微服务名称',
  `MS_API_URI` varchar(256) DEFAULT NULL COMMENT '微服务接口路径',
  `DB_SOURCE_CODE` varchar(20) DEFAULT NULL COMMENT '数据源编码',
  `API_CHANNEL_CODE` varchar(20) DEFAULT NULL COMMENT '接口通道编码',
  `VIEW_CATEGORY_CODE` varchar(20) DEFAULT NULL COMMENT '视图分类编码',
  PRIMARY KEY (`ID`),
  UNIQUE KEY `UK_CODE` (`TENANT_ID`,`CODE`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视图信息表';

-- BASE TABLE: `lc_view_category`  (视图分类信息表)
CREATE TABLE `lc_view_category` (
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
  `CODE` varchar(20) NOT NULL COMMENT '编码',
  `SORT_ORDER` int NOT NULL DEFAULT '0' COMMENT '数字越大排序越靠前',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视图分类信息表';

-- BASE TABLE: `lc_view_version_record`  (视图版本记录表)
CREATE TABLE `lc_view_version_record` (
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
  `VIEW_ID` bigint NOT NULL COMMENT '页面ID',
  `VERSION_NUM` varchar(20) NOT NULL COMMENT '版本号',
  `CURRENT_VERSION` tinyint(1) NOT NULL DEFAULT '0' COMMENT '是否当前版本 (0:否 1：是)',
  `CONTENT` text COMMENT '内容',
  `GEN_TIME` datetime NOT NULL COMMENT '生成时间',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='视图版本记录表';
