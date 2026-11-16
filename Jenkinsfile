#!/usr/bin/env groovy

def date = new Date()
def starttime = System.currentTimeMillis()

def dockerRegistry ="docker.tcc-cloud.com"
def projectName = "psp"
def appVersion = "1.1.5"
def profiles = "prod"
def appNames = ['iims']

pipeline {
    agent {
        label 'TCC008'
    }

    stages {
        stage('Code Checkout') {
            steps {
                println("begin: Code Checkout ready in ${(System.currentTimeMillis() - starttime) / 1000}  seconds")
                echo '**************************Code Checkout from Subversion*************************'
				dir('.') {
					echo 'Checking..'
					checkout([$class: 'GitSCM', branches: [[name: '*/master']], doGenerateSubmoduleConfigurations: false, extensions: [], submoduleCfg: [], userRemoteConfigs: [[credentialsId: 'jenkins-git', url: 'https://git.tcc-cloud.com/tccpsp/psp-iims.git']]])
					echo 'check out completed'
				}
            }
        }

        stage('Docker build && push') {
            steps {
                script {
                    withDockerRegistry(credentialsId: 'jenkins-docker', url: "https://${dockerRegistry}") {
                        for (int i = 0; i < appNames.size(); i++) {
                            echo "**************************${appNames[i]} *********************"
                            //Docker Clean
                            echo "Docker Clean Stage"
                            sh label: '', script: " (docker rmi ${dockerRegistry}/${projectName}/${appNames[i]}:${appVersion} > /dev/null && echo rmi image ${dockerRegistry}/${projectName}/${appNames[i]}:${appVersion} ) 2>/dev/null || true "
                            //Docker Build
                            dir(".") {
                                echo "Docker Build Stage"
                                sh label: 'build', script: "docker build -t ${dockerRegistry}/${projectName}/${appNames[i]}:${appVersion}  ."
                            }
                            //Docker Push
                            dir(".") {

                                echo "4.Push Docker Image Stage"
                                sh label: 'Push', script: "docker push ${dockerRegistry}/${projectName}/${appNames[i]}:${appVersion}"
                            }

                        }

                        // docker clear images none
                        echo "Docker Clean Stage"
                        sh label: 'docker clear images', script: " (docker rmi `docker images|grep none|awk '{print \$3 }'|xargs` > /dev/null && echo docker rmi `docker images|grep none|awk '{print \$3 }'|xargs` ) 2>/dev/null || true "

                    }

                }
            }
        }

        stage('Docker Container List') {
            steps {
                script {
                    echo "*************************Docker Container List*********************************"
                    sh label: '', script: "docker images | grep ${dockerRegistry}/${projectName}/"
                    println(" Total cost  ${(System.currentTimeMillis() - starttime) / 1000}  seconds")
                    echo "Build Date ${(date.format('yyyy/MM/dd HH:mm', TimeZone.getTimeZone('Asia/Shanghai')))} "
                    echo "BUILD_NUMBER  ${ env.BUILD_NUMBER } "
                    echo "BUILD_DISPLAY_NAME  ${ env.BUILD_DISPLAY_NAME } "
                }
            }
        }

    }
}