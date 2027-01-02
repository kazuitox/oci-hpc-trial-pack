#!/bin/python3
import fcntl
import subprocess
import datetime
import time
import sys, os
import traceback
import json
import copy
import yaml
import re

lockfile = '/opt/oci-hpc/autoscaling/clusters/.scheduler.lock'
queues_conf_file = "/opt/oci-hpc/conf/queues.conf"

# seconds for a cluster to stay alive
idle_time=600 #seconds

script_path='/opt/oci-hpc/bin'
sys.path.insert(0, script_path)
from autoscaling_requests import creationRequests, dynamic_type

def israckaware():
    rackware=False
    if os.path.isfile("/opt/oci-hpc/conf/variables.tf"):
        variablefile=open("/opt/oci-hpc/conf/variables.tf",'r')
        for line in variablefile:
            if "\"rack_aware\"" in line and ("true" in line or "True" in line or "yes" in line or "Yes" in line) :
                rackware=True
                break
    return rackware

def getTopology(clusterName):
    out = subprocess.Popen(['scontrol','show','topology',clusterName], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    stdout,stderr = out.communicate()
    for item in stdout.strip().split():
        if item.startswith("Nodes="):
            nodes_condensed=item.split("Nodes=")[1]
            out2 = subprocess.Popen(['scontrol','show','hostname',nodes_condensed], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            stdout2,stderr2 = out2.communicate()    
            print(stdout2.strip().split())
            return stdout2.strip().split()
    return []
class SafetyCheckError(Exception):
    pass


def runSlurm(args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('SQUEUE_')}
    env['LC_ALL'] = 'C'
    try:
        return subprocess.check_output(args, universal_newlines=True, timeout=20, env=env)
    except (OSError, subprocess.SubprocessError) as error:
        raise SafetyCheckError(str(error))


def getJobs(job_id=None):
    # Use a delimiter that is not a Slurm feature OR operator. %r is the
    # reason code or description, %E the remaining dependency and %i preserves array IDs.
    args = ['squeue', '--local', '--noheader', '--array',
            '--states=PENDING', '--format=%T;%i;%f;%D;%P;%u;%E;%r']
    if job_id is not None:
        # Query the parent, then require an exact task/component ID below.
        args.append('--jobs=' + re.split(r'[_+]', str(job_id))[0])
    return runSlurm(args).splitlines()


def stillPending(request, config):
    job = request[3]
    try:
        matches = [item for item in creationRequests(getJobs(job), config, len(request) > 5)
                   if item[3] == job]
    except SafetyCheckError as error:
        print('Cannot recheck job {}: {}'.format(job, error))
        return False
    return matches == [request]


def getClusters():
    out = subprocess.Popen(['sinfo','-hN','-o','\"%T %E %D %N\"'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    stdout,stderr = out.communicate()
    return stdout.split("\n")

def getNodeDetails(node):
    out = subprocess.Popen(['sinfo','-h','-n',node,'-o','"%f %R"'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    stdout,stderr = out.communicate()
    for pot_output in stdout.split("\n"):
        if not "(null)" in pot_output and pot_output.strip() != '':
            output=pot_output
            if output[0] == '"':
                output=output[1:]
            if output[-1] == '"':
                output=output[:-1]
        else:
            continue
    return output

def getIdleTime(node):
    out = subprocess.Popen(["sacct -X -n -S 01/01/01 -N "+node+" -o End | tail -n 1"],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,shell=True,universal_newlines=True)
    stdout,stderr = out.communicate()
    last_end_time = None
    try:
        last_end_time = datetime.datetime.strptime(stdout.strip(),"%Y-%m-%dT%H:%M:%S")
    except:
        pass
    out = subprocess.Popen(["scontrol show node "+node+" | grep SlurmdStartTime | awk '{print $2}'"],stdout=subprocess.PIPE, stderr=subprocess.STDOUT,shell=True,universal_newlines=True)
    stdout,stderr = out.communicate()
    try: 
        cluster_start_time=datetime.datetime.strptime(stdout.split("\n")[0].split("=")[1],"%Y-%m-%dT%H:%M:%S")
    except:
        print ("The cluster start time of node "+node+" could not be found")
        print ("There seems to be an issue with the command")
        print ("scontrol show node "+node+" | grep SlurmdStartTime | awk '{print $2}'")
        print ("Here is the output it generated")
        print (stdout)
        print ("The node will be deleted")
        cluster_start_time=datetime.datetime.now()-datetime.timedelta(hours=24)
    if last_end_time is None:
        right_time=cluster_start_time
    else:
        right_time=max([cluster_start_time,last_end_time])
    return ( datetime.datetime.now() - right_time ).total_seconds()

# Get the last time a node state was changed. This is used to get how long a cluster has been idle for
def getQueueConf(queue_file):
    with open(queue_file) as file:
        try:
            data = yaml.load(file,Loader=yaml.FullLoader)
        except:
            data = yaml.load(file)
        return data["queues"]

def getQueue(config,queue_name):
    for queue in config:
        if queue["name"]==queue_name:
            return queue
    return None

def getDefaultsConfig(config,queue_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if "default" in instance_type.keys():
                    if instance_type["default"]:
                        return {"queue":partition["name"], "instance_type":instance_type["name"], "shape":instance_type["shape"], "cluster_network":instance_type["cluster_network"], "instance_keyword":instance_type["instance_keyword"]}
            if len(partition["instance_types"])>0:
                instance_type=partition["instance_types"][0]
                print ("No default configuration was found, there may be a problem in your queues.conf file")
                print ("Selecting "+instance_type["name"]+" as default")
                return {"queue":partition["name"], "instance_type":instance_type["name"], "shape":instance_type["shape"], "cluster_network":instance_type["cluster_network"], "instance_keyword":instance_type["instance_keyword"]}
    print ("The queue "+queue_name+" was not found in the queues.conf file")
    return None

def getJobConfig(config,queue_name,instance_type_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_type_name == instance_type["name"]:
                    return {"queue":partition["name"], "instance_type":instance_type["name"], "shape":instance_type["shape"], "cluster_network":instance_type["cluster_network"], "instance_keyword":instance_type["instance_keyword"]}
    return None

def getQueueLimits(config,queue_name,instance_type_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_type_name == instance_type["name"]:
                    return {"max_number_nodes": int(instance_type["max_number_nodes"]), "max_cluster_size": int(instance_type["max_cluster_size"]),"max_cluster_count": int(instance_type["max_cluster_count"])}
    return {"max_number_nodes": 0, "max_cluster_size": 0,"max_cluster_count": 0}

def getInstanceType(config,queue_name,instance_keyword):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_keyword == instance_type["instance_keyword"]:
                    return instance_type["name"]
    return None

def parseClusterName(config,cluster_name):
    # Cluster directories use <queue>-<index>-<instance_keyword>. Resolve the
    # queue from queues.conf so queue names containing '-' remain unambiguous.
    for partition in sorted(config, key=lambda item: len(item["name"]), reverse=True):
        queue_name=partition["name"]
        prefix=queue_name+'-'
        if not cluster_name.startswith(prefix):
            continue
        remainder=cluster_name[len(prefix):]
        cluster_number,separator,instance_keyword=remainder.partition('-')
        if not separator or not cluster_number.isdigit():
            continue
        if any(instance_keyword == item["instance_keyword"] for item in partition["instance_types"]):
            return queue_name,int(cluster_number),instance_keyword
    return None

def getResizeNodeName(node,hosts_entry):
    for hosts_line in hosts_entry.splitlines():
        fields=hosts_line.split()
        if node not in fields or len(fields) < 2:
            continue
        # etc-hosts.j2 writes the OCI/Ansible inventory name as the fourth
        # field.  This is also correct for Compute Cluster, whose Slurm/OS
        # hostname is intentionally different from the OCI display name.
        if len(fields) >= 4:
            return fields[3]
        for alt_name in fields[1:]:
            if alt_name.startswith('inst-'):
                return alt_name
    return node

def isPermanent(config,queue_name,instance_type_name):
    for partition in config:
        if queue_name == partition["name"]:
            for instance_type in partition["instance_types"]:
                if instance_type_name == instance_type["name"]:
                    return instance_type["permanent"]
    return None

def getAllClusterNames(config):
    availableNames={}
    for partition in config:
        availableNames[partition["name"]]={}
        for instance_type in partition["instance_types"]:
            availableNames[partition["name"]][instance_type["name"]]=range(1,int(instance_type["max_cluster_count"])+1)
    return availableNames

def getClusterName(node):
    out = subprocess.Popen(['scontrol','show','topology',node], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    stdout,stderr = out.communicate()
    clusterName = None
    try:
        if len(stdout.split('\n')) > 2:
            for output in stdout.split('\n')[:-1]:
                if "Switches=" in output:
                    clusterName=output.split()[0].split('SwitchName=')[1]
                    break
                elif "SwitchName=inactive-" in output:
                    continue
                else:
                    clusterName=output.split()[0].split('SwitchName=')[1]
        elif len(stdout.split('\n')) == 2:
            clusterName=stdout.split('\n')[0].split()[0].split('SwitchName=')[1]
        if clusterName.startswith("inactive-"):
            return "NOCLUSTERFOUND"
    except: 
        print('No ClusterName could be found for '+node)
        return "NOCLUSTERFOUND"
    return clusterName

def getstatus_slurm():
    try:
        cluster_to_build = creationRequests(getJobs(), config, include_constraint=True)
    except SafetyCheckError as error:
        print('Skipping creation: {}'.format(error))
        cluster_to_build = []
    registered = {}
    cluster_to_destroy=[]
    current_nodes={}
    building_nodes={}
    running_cluster=[]
    nodes_to_destroy_temp={}
    nodes_to_destroy={}
    # Get Cluster to destroy, or nodes to destroy
    for line in getClusters():
        if len(line.split()) == 0:
            break
        old_nodes=line.split()[-1].split(',')
        brokenListOfNodes=False
        nodes=[]
        for node in old_nodes:
            if brokenListOfNodes:
                if ']' in node:
                    brokenListOfNodes=False
                    nodes.append(currentNode+','+node)
                else:
                    currentNode=currentNode+','+node
            elif '[' in node and not ']' in node:
                brokenListOfNodes=True
                currentNode=node
            else:
                nodes.append(node)
        clusters = []
        for node in nodes:
            if node[-1]=="\"":
                node=node[:-1]
            if node[0]=="\"":
                node=node[1:]
            details=getNodeDetails(node).split(' ')
            features=details[0].split(',')
            queue=details[-1]
            clustername=getClusterName(node)
            if clustername is None:
                continue
            instanceType=features[-1]
            registered.setdefault((clustername, queue, instanceType), set()).add(node)
            if queue in current_nodes.keys():
                if instanceType in current_nodes[queue].keys():
                    current_nodes[queue][instanceType]+=1
                else:
                    current_nodes[queue][instanceType]=1
            else:
                current_nodes[queue]={instanceType:1}
            if line.split()[0] == '\"idle' or line.split()[0] == '\"down' or line.split()[0].endswith('*'):
                if not line.split()[0].endswith('*') and clustername == "NOCLUSTERFOUND": 
                    continue
                if not os.path.isdir(os.path.join(clusters_path,clustername)) and clustername != "NOCLUSTERFOUND":
                    continue
                node_idle_time=getIdleTime(node)
                if node_idle_time<idle_time:
                    print (clustername + " is too young to die : "+str(node_idle_time) + " : "+node)
                    continue
                if isPermanent(config,queue,instanceType) is None :
                    continue
                elif isPermanent(config,queue,instanceType):
                    continue
                if not clustername in nodes_to_destroy_temp.keys():
                    nodes_to_destroy_temp[clustername]=[]
                nodes_to_destroy_temp[clustername].append(node)
            elif line.split()[0] == '\"allocated' or line.split()[0] == '\"mixed':
                if not clustername in running_cluster:
                    running_cluster.append(clustername)
    cluster_to_destroy=[]
    for clustername in nodes_to_destroy_temp.keys():
        destroyEntireCluster=True
        if clustername in running_cluster or clustername == "NOCLUSTERFOUND":
            nodes_to_destroy[clustername]=nodes_to_destroy_temp[clustername]
            destroyEntireCluster=False
        else:
            for node in getTopology(clustername):
                if not node in nodes_to_destroy_temp[clustername]:
                    nodes_to_destroy[clustername]=nodes_to_destroy_temp[clustername]
                    destroyEntireCluster=False
                    break
        if destroyEntireCluster:
            cluster_to_destroy.append([clustername])

    cluster_building=[]
    cluster_destroying=[]

    used_index={}
    for clusterName in os.listdir(clusters_path):
        cluster_details=parseClusterName(config,clusterName)
        if cluster_details is None:
            continue
        queue,clusterNumber,instance_keyword=cluster_details
        instanceType=getInstanceType(config,queue,instance_keyword)
        if not queue in used_index.keys():
            used_index[queue]={}
        if not instanceType in used_index[queue].keys():
            used_index[queue][instanceType]=[]
        used_index[queue][instanceType].append(clusterNumber)

        if os.path.isfile(os.path.join(clusters_path,clusterName,'currently_building')):
            with open(os.path.join(clusters_path,clusterName,'currently_building'),'r') as f:
                line = f.read()
                nodes = line.split()[0]
                instance_type = line.split()[1]
                queue = line.split()[2]
            try:
                cluster_building.append([int(nodes),instance_type,queue])
                key = (clusterName, queue, instance_type)
                remaining = max(0, int(nodes) - len(registered.get(key, ())))
                counts = building_nodes.setdefault(queue, {})
                counts[instance_type] = counts.get(instance_type, 0) + remaining
            except ValueError:
                print ('The cluster '+ clusterName + ' does not have a valid entry for \"currently_building\"')
                print ('Ignoring')
                continue
        if os.path.isfile(os.path.join(clusters_path,clusterName,'currently_destroying')):
            cluster_destroying.append(clusterName)
    return cluster_to_build,cluster_to_destroy,nodes_to_destroy,cluster_building,cluster_destroying,used_index,current_nodes,building_nodes

def getAutoscaling():
    out = subprocess.Popen(["cat /etc/ansible/hosts | grep 'autoscaling =' | awk -F  '= ' '{print $2}'"],stdout=subprocess.PIPE, stderr=subprocess.STDOUT,shell=True,universal_newlines=True)
    stdout,stderr = out.communicate()
    output = stdout.split("\n")
    autoscaling_value=False
    for i in range(0,len(output)-1):
        autoscaling_value=output[i]
    return autoscaling_value

autoscaling = getAutoscaling()

if autoscaling == "true":

    # Keep the inode stable across releases. Closing the descriptor releases
    # the lock even on process death. The optional resize cron shares it.
    scheduler_lock = open(lockfile, 'a+')
    try:
        fcntl.flock(scheduler_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        scheduler_lock.close()
        print("Autoscaling is already running")
        sys.exit(0)
    try:
        print('', time.strftime('%Y-%m-%d %H:%M:%S'), sep='\n', flush=True)
        path = os.path.dirname(os.path.dirname(os.path.realpath(sys.argv[0])))
        clusters_path = os.path.join(path,'clusters')
        config = getQueueConf(queues_conf_file)

        cluster_to_build,cluster_to_destroy,nodes_to_destroy,cluster_building,cluster_destroying,used_index,current_nodes,building_nodes=getstatus_slurm()

        sys.path.insert(0, script_path)
        from autoscaling_guard import scheduler_creation_requests
        cluster_to_build = scheduler_creation_requests(cluster_to_build)
        if cluster_to_build:
            print(cluster_to_build, 'cluster_to_build')
        print (cluster_to_destroy,'cluster_to_destroy')
        print (nodes_to_destroy,'nodes_to_destroy')
        print (cluster_building,'cluster_building')
        print (cluster_destroying,'cluster_destroying')
        print (current_nodes,'current_nodes')
        print (building_nodes,'building_nodes')

        for i in cluster_building:
            for j in cluster_to_build:
                if i[0]==j[0] and i[1]==j[1] and i[2]==j[2]:
                    cluster_to_build.remove(j)
                    break
        for cluster in cluster_to_destroy:
            cluster_name=cluster[0]
            print ("Deleting cluster "+cluster_name)
            subprocess.Popen([script_path+'/delete_cluster.sh',cluster_name])
            time.sleep(5)

        for cluster_name in nodes_to_destroy.keys():
            print ("Resizing cluster "+cluster_name)
            initial_nodes=[]
            unreachable_nodes=[]
            if cluster_name == "NOCLUSTERFOUND":
                subprocess.Popen([script_path+'/resize.sh','remove_unreachable','--nodes']+nodes_to_destroy[cluster_name]+['--quiet'])
                continue
            for node in nodes_to_destroy[cluster_name]:
                try:
                    alt_names=subprocess.check_output(["grep","-w","--",node,"/etc/hosts"],universal_newlines=True)
                    initial_nodes.append(getResizeNodeName(node,alt_names))
                except:
                    unreachable_nodes.append(node)    
            if len(initial_nodes) > 0:
                subprocess.Popen([script_path+'/resize.sh','--force','--cluster_name',cluster_name,'remove','--remove_unreachable','--nodes']+initial_nodes+['--quiet'])
            if len(unreachable_nodes) > 0:
                subprocess.Popen([script_path+'/resize.sh','--cluster_name',cluster_name,'remove_unreachable','--nodes']+unreachable_nodes+['--quiet'])
            time.sleep(1)

        for index,cluster in enumerate(cluster_to_build):
            nodes=cluster[0]
            instance_type = cluster[1]
            queue=cluster[2]
            jobID=str(cluster[3])
            user=str(cluster[4])
            if not dynamic_type(config, queue, instance_type) or not stillPending(cluster, config):
                continue
            jobconfig=getJobConfig(config,queue,instance_type)
            limits=getQueueLimits(config,queue,instance_type)
            try:
                clusterCount=len(used_index[queue][instance_type])
            except:
                clusterCount=0
            if clusterCount>=limits["max_cluster_count"]:
                print ("This would go over the number of running clusters, you have reached the max number of clusters")
                continue
            nextIndex=None
            if clusterCount==0:
                if queue in used_index.keys():
                    used_index[queue][instance_type]=[1]
                else:
                    used_index[queue]={instance_type:[1]}
                nextIndex=1
            else:
                for i in range(1,10000):
                    if not i in used_index[queue][instance_type]:
                        nextIndex=i
                        used_index[queue][instance_type].append(i)
                        break
            clusterName=queue+'-'+str(nextIndex)+'-'+jobconfig["instance_keyword"]
            if not queue in current_nodes.keys():
                current_nodes[queue]={instance_type:0}
            else:
                if not instance_type in current_nodes[queue].keys():
                    current_nodes[queue][instance_type]=0
            if not queue in building_nodes.keys():
                building_nodes[queue]={instance_type:0}
            else:
                if not instance_type in building_nodes[queue].keys():
                    building_nodes[queue][instance_type]=0
            if nodes > limits["max_cluster_size"]:
                print ("Cluster "+clusterName+" won't be created, it would go over the total number of nodes per cluster limit")
            elif current_nodes[queue][instance_type] + building_nodes[queue][instance_type] + nodes > limits["max_number_nodes"]:
                print ("Cluster "+clusterName+" won't be created, it would go over the total number of nodes limit")
            else:
                current_nodes[queue][instance_type]+=nodes
                clusterCount+=1
                subprocess.Popen([sys.executable,script_path+'/autoscaling_guard.py','run',str(nodes),clusterName,instance_type,queue,jobID,user])
                time.sleep(5)

    except Exception:
        traceback.print_exc()
    finally:
        scheduler_lock.close()
else:
    print("Autoscaling is false")
    exit()
