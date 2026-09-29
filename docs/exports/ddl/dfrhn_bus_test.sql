-- ===========================================================
-- 数据库: dfrhn_bus_test
-- 导出时间: 2026-09-20 16:40:57
-- 字符集: utf8mb4 / 排序规则: utf8mb4_general_ci
-- ===========================================================

CREATE DATABASE IF NOT EXISTS `dfrhn_bus_test`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE general_ci;
USE `dfrhn_bus_test`;


-- BASE TABLE: `bus_invoice_data`  (开票数据表)
CREATE TABLE `bus_invoice_data` (
  `ID` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `FLOW_ID` bigint NOT NULL COMMENT '关联 BUS_INVOICE_FLOW.ID',
  `TENANT_ID` bigint NOT NULL COMMENT '租户ID',
  `REQUEST_ID` varchar(32) NOT NULL COMMENT '航信请求流水号',
  `ORDER_NO` varchar(32) NOT NULL COMMENT '订单号',
  `INVOICE_TYPE_CODE` varchar(3) DEFAULT NULL COMMENT '发票类型',
  `INVOICE_CODE` varchar(20) DEFAULT NULL COMMENT '发票代码',
  `INVOICE_NO` varchar(20) DEFAULT NULL COMMENT '发票号码',
  `INVOICE_STATUS` varchar(2) DEFAULT NULL COMMENT '发票状态',
  `ISSUE_DATE` datetime DEFAULT NULL COMMENT '开票日期',
  `TAX_EXCLUSIVE_AMT` decimal(16,2) DEFAULT NULL COMMENT '不含税金额',
  `TAX_TOTAL_AMT` decimal(16,2) DEFAULT NULL COMMENT '税额',
  `TAX_INCLUSIVE_AMT` decimal(16,2) DEFAULT NULL COMMENT '价税合计',
  `BUYER_TAX_ID` varchar(20) DEFAULT NULL COMMENT '购方识别号',
  `BUYER_NAME` varchar(100) DEFAULT NULL COMMENT '购方名称',
  `SELLER_TAX_ID` varchar(20) DEFAULT NULL COMMENT '销方识别号',
  `SELLER_NAME` varchar(100) DEFAULT NULL COMMENT '销方名称',
  `CHECK_CODE` varchar(22) DEFAULT NULL COMMENT '校验码',
  `FILE_URL` varchar(500) DEFAULT NULL COMMENT 'PDF URL',
  `NOTE` varchar(500) DEFAULT NULL COMMENT '备注',
  `CHECKER` varchar(20) DEFAULT NULL COMMENT '复核人',
  `PAYEE` varchar(20) DEFAULT NULL COMMENT '收款人',
  `INVOICE_CLERK` varchar(20) DEFAULT NULL COMMENT '开票人',
  `ORIGINAL_INVOICE_CODE` varchar(20) DEFAULT NULL COMMENT '原发票代码',
  `ORIGINAL_INVOICE_NO` varchar(20) DEFAULT NULL COMMENT '原发票号码',
  `RED_REASON` varchar(100) DEFAULT NULL COMMENT '冲红原因',
  `CREATE_TIME` datetime NOT NULL COMMENT '创建时间',
  `UPDATE_TIME` datetime NOT NULL COMMENT '更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL DEFAULT '0' COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人名称',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人名称',
  PRIMARY KEY (`ID`),
  KEY `IDX_FLOW_ID` (`FLOW_ID`),
  KEY `IDX_REQUEST_ID` (`REQUEST_ID`),
  KEY `IDX_ORDER_NO` (`ORDER_NO`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='开票数据表';

-- BASE TABLE: `bus_invoice_flow`  (开票流水记录表)
CREATE TABLE `bus_invoice_flow` (
  `ID` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `TENANT_ID` bigint NOT NULL COMMENT '租户ID',
  `RECEIPT_NO` varchar(32) NOT NULL COMMENT '款台小票号',
  `ORDER_NO` varchar(32) NOT NULL COMMENT '订单号',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `MALL_NAME` varchar(128) NOT NULL COMMENT '门店名称',
  `MALL_CODE` varchar(32) NOT NULL COMMENT '门店编码',
  `AMOUNT` decimal(18,2) NOT NULL COMMENT '开票金额',
  `STATUS` smallint NOT NULL DEFAULT '0' COMMENT '0=待开票 1=已开票 2=已红冲 3=已撤销 4=推送中 5=推送失败',
  `REQUEST_ID` varchar(32) NOT NULL DEFAULT '' COMMENT '请求流水号',
  `FAILED_AT` datetime DEFAULT NULL COMMENT '最近失败时间',
  `RETRY_COUNT` smallint DEFAULT '0' COMMENT '重试次数',
  `REMARK` varchar(500) DEFAULT NULL COMMENT '备注',
  `CREATE_TIME` datetime NOT NULL COMMENT '创建时间',
  `UPDATE_TIME` datetime NOT NULL COMMENT '更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint DEFAULT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人名称',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人名称',
  PRIMARY KEY (`ID`),
  UNIQUE KEY `UK_ORDER_MALL` (`ORDER_NO`,`MALL_ID`),
  UNIQUE KEY `UK_REQUEST_ID` (`REQUEST_ID`),
  KEY `IDX_RECEIPT_NO` (`RECEIPT_NO`),
  KEY `IDX_STATUS` (`STATUS`)
) ENGINE=InnoDB AUTO_INCREMENT=639 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='开票流水记录表';

-- BASE TABLE: `bus_invoice_item`  (开票商品明细表)
CREATE TABLE `bus_invoice_item` (
  `ID` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `DATA_ID` bigint NOT NULL COMMENT '关联 BUS_INVOICE_DATA.ID',
  `TENANT_ID` bigint NOT NULL COMMENT '租户ID',
  `LINE_NO` int DEFAULT NULL COMMENT '行号',
  `NATURE_LINES` smallint DEFAULT NULL COMMENT '行性质',
  `ITEM_NAME` varchar(92) DEFAULT NULL COMMENT '商品名称',
  `SPEC` varchar(40) DEFAULT NULL COMMENT '规格型号',
  `UNIT` varchar(22) DEFAULT NULL COMMENT '单位',
  `QUANTITY` decimal(21,13) DEFAULT NULL COMMENT '数量',
  `PRICE` decimal(24,13) DEFAULT NULL COMMENT '单价',
  `AMOUNT` decimal(16,2) DEFAULT NULL COMMENT '金额',
  `TAX_SCHEME` decimal(5,3) DEFAULT NULL COMMENT '税率',
  `TAX_AMOUNT` decimal(16,2) DEFAULT NULL COMMENT '税额',
  `DISCOUNT_AMT` decimal(16,2) DEFAULT NULL COMMENT '折扣金额',
  `DISCOUNT_TAX` decimal(16,2) DEFAULT NULL COMMENT '折扣税额',
  `PRODUCT_CODE` varchar(19) DEFAULT NULL COMMENT '税收分类编码',
  `SELF_PRODUCT_CODE` varchar(20) DEFAULT NULL COMMENT '企业自编码',
  `CREATE_TIME` datetime NOT NULL COMMENT '创建时间',
  `UPDATE_TIME` datetime NOT NULL COMMENT '更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL DEFAULT '0' COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人名称',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人名称',
  PRIMARY KEY (`ID`),
  KEY `IDX_DATA_ID` (`DATA_ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='开票商品明细表';

-- BASE TABLE: `customs_withhold_log`  (海关暂扣与解除接口记录)
CREATE TABLE `customs_withhold_log` (
  `TENANT_ID` int NOT NULL COMMENT '租户ID',
  `ID` bigint NOT NULL COMMENT 'ID',
  `WORK` varchar(8) NOT NULL COMMENT '业务类型 1：暂扣或解除强退，0：解除暂扣或强退',
  `WORK_TYPE` int DEFAULT NULL COMMENT '操作类型 不传或空：海关暂扣业务，1：强退业务',
  `PICKUP_NO` varchar(64) NOT NULL COMMENT '提货单号（订单号），一个单号一条记录',
  `RECEIVE_TIME` datetime NOT NULL COMMENT '录入时间（收到请求的时间）',
  `CREATE_TIME` datetime NOT NULL COMMENT '记录创建时间',
  `UPDATE_TIME` datetime DEFAULT NULL COMMENT '记录最后更新时间',
  `CREATOR_TYPE` varchar(20) DEFAULT NULL COMMENT '创建人类型',
  `CREATOR_ID` bigint NOT NULL COMMENT '创建人ID',
  `CREATOR_NAME` varchar(60) DEFAULT NULL COMMENT '创建人姓名',
  `UPDATER_TYPE` varchar(20) DEFAULT NULL COMMENT '更新人类型',
  `UPDATER_ID` bigint DEFAULT NULL COMMENT '更新人ID',
  `UPDATER_NAME` varchar(60) DEFAULT NULL COMMENT '更新人姓名',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='海关暂扣与解除接口记录';

-- BASE TABLE: `ofs_sync_data`  (异构系统同步数据_运行中)
CREATE TABLE `ofs_sync_data` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` mediumtext CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` mediumtext CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='异构系统同步数据_运行中';

-- BASE TABLE: `ofs_sync_data_success`  (异构系统同步数据_已成功)
CREATE TABLE `ofs_sync_data_success` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` mediumtext CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` mediumtext CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='异构系统同步数据_已成功';

-- BASE TABLE: `sys_sync_data_main`  (主数据对外同步_运行中)
CREATE TABLE `sys_sync_data_main` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='主数据对外同步_运行中';

-- BASE TABLE: `sys_sync_data_main_success`  (主数据对外同步_已成功)
CREATE TABLE `sys_sync_data_main_success` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='主数据对外同步_已成功';

-- BASE TABLE: `sys_sync_data_member`  (会员对外同步_运行中)
CREATE TABLE `sys_sync_data_member` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `DOCUMENT_ID` bigint DEFAULT NULL COMMENT '单据ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='会员对外同步_运行中';

-- BASE TABLE: `sys_sync_data_member_success`  (会员对外同步_已成功)
CREATE TABLE `sys_sync_data_member_success` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `DOCUMENT_ID` bigint DEFAULT NULL COMMENT '单据ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='会员对外同步_已成功';

-- BASE TABLE: `sys_sync_data_order`  (订单对外同步_运行中)
CREATE TABLE `sys_sync_data_order` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `ORDER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单类型',
  `ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单号',
  `ORIGINAL_ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '原订单号',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `ORDER_ID` bigint NOT NULL COMMENT '订单ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='订单对外同步_运行中';

-- BASE TABLE: `sys_sync_data_order_success`  (订单对外同步_已成功)
CREATE TABLE `sys_sync_data_order_success` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `ORDER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单类型',
  `ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单号',
  `ORIGINAL_ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '原订单号',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `ORDER_ID` bigint DEFAULT NULL COMMENT '订单ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='订单对外同步_已成功';

-- BASE TABLE: `sys_sync_member_data_order`  (订单同步大会员系统_运行中)
CREATE TABLE `sys_sync_member_data_order` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `ORDER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单类型',
  `ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单号',
  `ORIGINAL_ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '原订单号',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `ORDER_ID` bigint NOT NULL COMMENT '订单ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='订单同步大会员系统_运行中';

-- BASE TABLE: `sys_sync_member_data_order_success`  (订单同步大会员系统_已成功)
CREATE TABLE `sys_sync_member_data_order_success` (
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
  `METHOD` varchar(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '方法',
  `DATA` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '数据',
  `RETRY_COUNT` int NOT NULL COMMENT '失败重试次数',
  `STATUS` varchar(16) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '状态(PENDING:待处理,RETRYING:重试中,FAIL:失败,SUCCESS:成功)',
  `RESULT` text CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci COMMENT '处理结果',
  `ORDER_TYPE` varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单类型',
  `ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '订单号',
  `ORIGINAL_ORDER_NO` varchar(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '原订单号',
  `MALL_ID` bigint NOT NULL COMMENT '门店ID',
  `ORDER_ID` bigint NOT NULL COMMENT '订单ID',
  PRIMARY KEY (`ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='订单同步大会员系统_已成功';
