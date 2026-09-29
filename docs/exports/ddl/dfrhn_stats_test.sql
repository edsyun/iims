-- ===========================================================
-- 数据库: dfrhn_stats_test
-- 导出时间: 2026-09-20 16:41:28
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_stats_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_stats_test`;


-- BASE TABLE: `brand_sale_day`  (品牌日销售数据)
CREATE TABLE `brand_sale_day` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `BILL_DATE` date NOT NULL COMMENT '日期',
  `YEARMONTH` int NOT NULL COMMENT '年月',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店名称',
  `BRAND_ID` bigint NOT NULL COMMENT '品牌ID',
  `BRAND_CODE` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '品牌代码',
  `BRAND_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '品牌名称',
  `BRAND_PINYIN_CODE` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '品牌拼音码',
  `BRAND_ENG_NAME` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '品牌英文名称',
  `AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售金额',
  `NUM` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售数量',
  `DISCOUNT_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售折扣金额',
  `GIVE_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售优惠券金额',
  `AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货金额',
  `NUM_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货数量',
  `DISCOUNT_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货折扣金额',
  `GIVE_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货优惠券金额',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='品牌日销售数据';

-- BASE TABLE: `data_archive_task_execute_record`  (数据归档任务执行记录表)
CREATE TABLE `data_archive_task_execute_record` (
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
  `ARCHIVE_MODE` varchar(20) DEFAULT NULL COMMENT '归档模式: full=全量 / incremental=增量',
  `CUTOFF_GEN_DAY` int DEFAULT NULL COMMENT '归档边界GEN_DAY(yyyymmdd)',
  `ARCHIVE_TABLES` varchar(2048) DEFAULT NULL COMMENT '归档的表名清单, 逗号隔开',
  `TASK_START_TIME` datetime DEFAULT NULL COMMENT '任务开始时间',
  `TASK_END_TIME` datetime DEFAULT NULL COMMENT '任务结束时间',
  `SUCCESS_FLAG` int DEFAULT NULL COMMENT '执行标记: 0执行中 1成功 2失败',
  `ERROR_MSG` text COMMENT '错误信息',
  `MALL_ID` bigint DEFAULT NULL COMMENT '门店ID',
  PRIMARY KEY (`ID`),
  KEY `IDX_MALL_TIME` (`MALL_ID`,`CREATE_TIME`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='数据归档任务执行记录表';

-- BASE TABLE: `data_archive_task_execute_record_detail`  (数据归档任务执行记录执行表)
CREATE TABLE `data_archive_task_execute_record_detail` (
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
  `RECORD_ID` bigint DEFAULT NULL COMMENT '任务执行记录ID(关联 DATA_ARCHIVE_TASK_EXECUTE_RECORD.ID)',
  `TABLE_NAME` varchar(64) DEFAULT NULL COMMENT '表名(热库物理表名, 如 POS_ORDER)',
  `GEN_DAY` int DEFAULT NULL COMMENT '生成日(yyyymmdd), 按天归档时记录本次处理的是哪一天',
  `HOT_COUNT` int DEFAULT NULL COMMENT '移动前热库待移数据量',
  `COLD_COUNT` int DEFAULT NULL COMMENT '移动后冷库存量',
  `STATUS` varchar(20) DEFAULT NULL COMMENT '状态: SUCCESS/MOVE_INCOMPLETE/DELETE_FAILED/FAILED',
  `ERROR_MSG` text COMMENT '错误信息',
  `SQL_TEXT` text COMMENT '归档执行的SQL(参数已内联), 多条分号分隔',
  `MALL_ID` bigint DEFAULT NULL COMMENT '门店ID',
  PRIMARY KEY (`ID`),
  KEY `IDX_TASK_LOG` (`RECORD_ID`),
  KEY `IDX_MALL_TIME` (`MALL_ID`,`CREATE_TIME`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='数据归档任务执行记录执行表';

-- BASE TABLE: `dayproce`  (日结记录表)
CREATE TABLE `dayproce` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `BILL_DATE` date DEFAULT NULL COMMENT '日结日期',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店名称',
  `START_TIME` datetime DEFAULT NULL COMMENT '执行开始时间',
  `END_TIME` datetime DEFAULT NULL COMMENT '执行结束时间',
  `ALL_SEQ` varchar(2000) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '所需执行步骤',
  `STATUS` smallint NOT NULL COMMENT '状态/步骤，0表示已经完成',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='日结记录表';

-- BASE TABLE: `dayproce_item`  (日结记录子表)
CREATE TABLE `dayproce_item` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `DAYPROCE_ID` bigint NOT NULL COMMENT '父ID',
  `SEQ` smallint NOT NULL COMMENT '执行步骤',
  `PROCE_NAME` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '执行过程名称',
  `START_TIME` datetime DEFAULT NULL COMMENT '执行开始时间',
  `END_TIME` datetime DEFAULT NULL COMMENT '执行结束时间',
  `MSG_LOG` text CHARACTER SET utf8mb4 COLLATE utf8mb4_bin COMMENT '执行信息',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='日结记录子表';

-- BASE TABLE: `mall_dayproce_config`  (门店日结配置)
CREATE TABLE `mall_dayproce_config` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL COMMENT '更新人姓名',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '门店名称',
  `ENABLE_DATE` date DEFAULT NULL COMMENT '日结启用时间',
  `T_DAY` smallint NOT NULL COMMENT '提前多少天,第一次执行时间,算当天',
  `T_HOUR` smallint NOT NULL COMMENT '启动小时，默认0',
  `T_MINUTE` smallint NOT NULL COMMENT '启动分钟，默认0',
  `STATUS` smallint NOT NULL COMMENT '状态，默认1',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='门店日结配置';

-- BASE TABLE: `pay_mode_sale_day`  (支付方式日销售数据)
CREATE TABLE `pay_mode_sale_day` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `BILL_DATE` date NOT NULL COMMENT '日期',
  `YEARMONTH` int NOT NULL COMMENT '年月',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店名称',
  `PAY_MODE_ID` bigint NOT NULL COMMENT '支付方式ID',
  `PAY_MODE_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '支付方式名称',
  `AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售金额',
  `NUM` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售数量',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='支付方式日销售数据';

-- BASE TABLE: `sku_sale_day`  (SKU日销售数据)
CREATE TABLE `sku_sale_day` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `BILL_DATE` date NOT NULL COMMENT '日期',
  `YEARMONTH` int NOT NULL COMMENT '年月',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店名称',
  `SKU_ID` bigint NOT NULL COMMENT 'SKU_ID',
  `SKU_CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'SKU销售代码',
  `SKU_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'SKU销售码名称',
  `SKU_ENG_NAME` varchar(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'SKU英文名称',
  `STORE_ID` bigint NOT NULL COMMENT '柜组ID',
  `STORE_CODE` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '柜组代码',
  `STORE_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '柜组名称',
  `PRICE` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '零售价',
  `AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售金额',
  `NUM` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售数量',
  `DISCOUNT_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售折扣金额',
  `GIVE_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售优惠券金额',
  `AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货金额',
  `NUM_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货数量',
  `DISCOUNT_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货折扣金额',
  `GIVE_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货优惠券金额',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='SKU日销售数据';

-- BASE TABLE: `store_sale_day`  (柜组日销售数据)
CREATE TABLE `store_sale_day` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '更新人姓名',
  `BILL_DATE` date NOT NULL COMMENT '日期',
  `YEARMONTH` int NOT NULL COMMENT '年月',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_CODE` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店代码',
  `MALL_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '门店名称',
  `STORE_ID` bigint NOT NULL COMMENT '柜组ID',
  `STORE_CODE` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '柜组代码',
  `STORE_NAME` varchar(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '柜组名称',
  `AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售金额',
  `NUM` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售数量',
  `DISCOUNT_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售折扣金额',
  `GIVE_AMOUNT` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '销售优惠券金额',
  `AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货金额',
  `NUM_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货数量',
  `DISCOUNT_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货折扣金额',
  `GIVE_AMOUNT_RETURN` decimal(15,4) NOT NULL DEFAULT '0.0000' COMMENT '退货优惠券金额',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='柜组日销售数据';
